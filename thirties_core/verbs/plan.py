"""Plan verbs: `place`, `change`, `take_off`, `replan`.

Each verb carries out only what its parameters specify and returns the rest: no hidden rules move, file, tick, or
re-schedule items. There are no word or regex gates on the user's message, and no background threads. Every plan item
a verb touches outside its parameters carries a reason (`VerbScope.tag_reason`) from `envelope.ALLOWED_BECAUSE`.

This module also holds the small helper library the other verb modules share (frozen clock, plans, a facts cache,
the list-note index and the Today-note line writers).
"""

from __future__ import annotations

import copy
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from thirties_core.astronomy import get_current_time
from thirties_core.clock import thirty_ceil
from thirties_core.day_edges import day_at, day_for, day_of, early_note
from thirties_core.joplin_engine import CHECKBOX_REGEX, DONE_CHECKBOX_REGEX, HEADING_REGEX
from thirties_core.models import DayPlan, EventSpan, SpanCategory, SpanStatus, TaskItem, new_span_id
from thirties_core.verbs import ops
from thirties_core.verbs.envelope import (
    ERR_AMBIGUOUS_TITLE,
    ERR_BAD_ARGS,
    ERR_DUPLICATE,
    ERR_NEEDS_CONFIRMATION,
    ERR_NOT_ALLOWED,
    ERR_UNKNOWN_ID,
    ERR_UNSUPPORTED,
    VerbContext,
    VerbError,
    end_on,
    fmt_hhmm,
    parse_day,
    parse_minutes,
    parse_time,
    strip_prefix,
    time_on,
)
from thirties_core.verbs.provenance import mark_app_written, norm, origin_of
from thirties_core.verbs.scope import active_scope

logger = logging.getLogger(__name__)

HEX16 = re.compile(r"^[0-9a-f]{16}$")
IF_TIME_HEADING = "If there's time"
USER_PLACED_KEY = "user_placed"  # shared setting: {"YYYY-MM-DD": [span ids]} (user_placed.py)
DEFAULT_MINUTES = 30
PLANNABLE = (SpanCategory.ACTIVITY, SpanCategory.TASK)


# ----------------------------------------------------------------------------
# Frozen clock and days
# ----------------------------------------------------------------------------

def gen_of(ctx: VerbContext) -> Any:
    return ctx.scheduler.config.general


def now_of(ctx: VerbContext) -> datetime:
    """The call's frozen "now" (the scope's), else the app clock."""
    scope = active_scope()
    if scope is not None and getattr(scope, "now", None) is not None:
        return scope.now
    return get_current_time(ctx.scheduler.tz)


def today_of(ctx: VerbContext, now: Optional[datetime] = None) -> date:
    computed = day_at(ctx.scheduler.state_db, gen_of(ctx), now or now_of(ctx))
    plan_tools = getattr(ctx, "plan_tools", None)
    day_plan = getattr(plan_tools, "day_plan", None)
    if day_plan is not None and day_plan.target_date == computed + timedelta(days=1):
        return day_plan.target_date  # pre-sunrise: plan is for the coming day
    return computed


def stamp_of(ctx: VerbContext) -> str:
    """UTC ISO of the frozen now, for `updated_at` (last-write-wins sync compares these strings)."""
    return now_of(ctx).astimezone(timezone.utc).isoformat()


def span_day(ctx: VerbContext, span: EventSpan) -> date:
    return day_of(ctx.scheduler.state_db, gen_of(ctx), span)


def days_for_refs(ctx: VerbContext, refs: Iterable[str], today: date) -> List[date]:
    """today, plus the date of each `p:<id>` span ref (direct DB lookup, no plan build)."""
    days = [today]
    db = ctx.scheduler.state_db
    for ref in refs:
        prefix, raw = strip_prefix(str(ref or ""))
        if prefix in ("p", ""):
            sp = db.get_span(raw)
            if sp is not None:
                d = span_day(ctx, sp)
                if d not in days:
                    days.append(d)
    return days


def discard_setup_capture() -> None:
    """Forget what the capture saw so far. Building a day plan runs the app's own set-up (default Work/Sleep,
    days off, away periods): idempotent bookkeeping that is not this call's change, so it is neither reported nor
    undone with it. Call only before the verb's own first write."""
    scope = active_scope()
    raw = getattr(scope, "_raw", None) if scope is not None else None
    if raw is not None:
        raw.execute("DELETE FROM temp.cap")


def prime(ctx: VerbContext, *days: date) -> Dict[date, DayPlan]:
    """Build the plans a write verb will touch, then drop the set-up writes from the capture."""
    out: Dict[date, DayPlan] = {}
    for d in days:
        if d not in out:
            out[d] = ctx.scheduler.build_day_plan(d)[0]
    discard_setup_capture()
    return out


def tag(item_id: str, because: str) -> None:
    scope = active_scope()
    if scope is not None:
        scope.tag_reason(item_id, because)


def bad(message: str, **kw: Any) -> VerbError:
    return VerbError(ERR_BAD_ARGS, message, **kw)


def is_envelope(span: EventSpan) -> bool:
    return span.category in (SpanCategory.WORK, SpanCategory.SLEEP)


def is_calendar(span: EventSpan) -> bool:
    return span.source == "calendar" or span.category == SpanCategory.CALENDAR


def active_planned(plan: DayPlan) -> List[EventSpan]:
    return [s for s in plan.spans if not s.shown_only and s.status not in (SpanStatus.SKIPPED,)]


# ----------------------------------------------------------------------------
# Facts and marks (derived from stored data only)
# ----------------------------------------------------------------------------

class Facts:
    """Per-call cache of the stored facts about plan items."""

    def __init__(self, ctx: VerbContext) -> None:
        from thirties_core.facts import SpanFacts
        from thirties_core.item_facts import LastingFacts

        self.db = ctx.scheduler.state_db
        self.spans = SpanFacts(self.db)
        self.store = LastingFacts(self.db)
        self._sf: Dict[str, Any] = {}
        self._ls: Dict[str, Any] = {}
        self._placed: Optional[set] = None

    def span(self, span_id: str) -> Any:
        if span_id not in self._sf:
            self._sf[span_id] = self.spans.get(span_id)
        return self._sf[span_id]

    def lasting(self, span: EventSpan) -> Any:
        """What the user said holds for this item every day (its own record only; never guessed from its title)."""
        from thirties_core.item_facts import Lasting, item_name

        key = item_name(span.title)
        if key not in self._ls:
            self._ls[key] = self.store.get(span.title) or Lasting(name=key)
        return self._ls[key]

    def placed_ids(self) -> set:
        if self._placed is None:
            ids: set = set()
            try:
                data = json.loads(self.db.get_shared_setting(USER_PLACED_KEY) or "{}")
                for v in (data or {}).values():
                    if isinstance(v, list):
                        ids.update(str(x) for x in v)
            except (ValueError, TypeError, AttributeError):
                pass
            self._placed = ids
        return self._placed

    def user_placed(self, span: EventSpan) -> bool:
        if span.given_start is not None and span.given_start.timestamp() == span.start_dt.timestamp():
            return True
        if span.time_source == "user":
            return True
        return span.id in self.placed_ids()

    def ties(self, span: EventSpan) -> List[str]:
        """Plan item ids this item is tied to (its after/before facts), by stored facts only."""
        sf = self.span(span.id)
        return sorted(set(list(sf.after) + list(sf.before)))

    def mark(self, span: EventSpan) -> str:
        """calendar > fixed > envelope > routine > started > placed_by_user > tied > flexible."""
        if is_calendar(span):
            return "calendar"
        sf = self.span(span.id)
        lasting = None if is_envelope(span) else self.lasting(span)
        if span.is_firm or sf.anchored or (lasting is not None and (lasting.fixed_at or lasting.time_set_by)):
            return "fixed"
        if is_envelope(span):
            return "envelope"
        if span.source == "routine" or str(span.id).startswith("routine-"):
            return "routine"
        if span.actual_start is not None or span.time_source in ("running", "auto_done"):
            return "started"
        if self.user_placed(span):
            return "placed_by_user"
        if self.ties(span) or (lasting is not None and (lasting.after or lasting.goes_with)):
            return "tied"
        return "flexible"

    def movable(self, span: EventSpan, *, tied_to: str = "") -> bool:
        """A planned task/activity that may be slid or re-laid out (flexible; tied only to `tied_to`)."""
        if span.shown_only or span.status != SpanStatus.PLANNED or span.category not in PLANNABLE:
            return False
        m = self.mark(span)
        if m == "flexible":
            return True
        return bool(m == "tied" and tied_to and tied_to in self.ties(span))

    def layout_facts(self, spans: List[EventSpan], day_start: datetime) -> Dict[str, Any]:
        """The facts a re-layout keeps for each item: its own plus what holds for its name every day."""
        from thirties_core.item_facts import item_name

        out = {s.id: copy.deepcopy(self.span(s.id)) for s in spans}
        by_name: Dict[str, List[str]] = {}
        for s in spans:
            by_name.setdefault(item_name(s.title), []).append(s.id)
        for s in spans:
            if is_envelope(s):
                continue
            lasting = self.lasting(s)
            f = out[s.id]
            f.after = sorted(set(f.after) | {i for n in lasting.after + lasting.goes_with
                                               for i in by_name.get(item_name(n), []) if i != s.id})
            f.goes_with = sorted({i for n in lasting.goes_with for i in by_name.get(item_name(n), []) if i != s.id})
            f.daylight = f.daylight or lasting.daylight
            nb = lasting.not_before_time(day_start)
            if nb is not None and (f.not_before is None or nb > f.not_before):
                f.not_before = nb
            f.anchored = f.anchored or bool(lasting.fixed_at) or bool(lasting.time_set_by)
        return out


def mark_user_placed(ctx: VerbContext, span: EventSpan, day: date) -> None:
    """The user gave this exact time: kept as the existing `user_placed` fact (shared setting)."""
    db = ctx.scheduler.state_db
    try:
        data = json.loads(db.get_shared_setting(USER_PLACED_KEY) or "{}")
        if not isinstance(data, dict):
            data = {}
    except (ValueError, TypeError):
        data = {}
    keep = {d: ids for d, ids in data.items() if isinstance(ids, list) and _recent_day(d, day)}
    ids = keep.setdefault(day.isoformat(), [])
    if span.id not in ids:
        ids.append(span.id)
    db.set_shared_setting(USER_PLACED_KEY, json.dumps(keep, sort_keys=True), stamp_of(ctx))


def _recent_day(iso: str, day: date) -> bool:
    try:
        return abs((date.fromisoformat(iso) - day).days) <= 3
    except ValueError:
        return False


def set_fixed(ctx: VerbContext, span: EventSpan, fixed: bool, fx: Facts) -> None:
    f = fx.span(span.id)
    f.anchored = bool(fixed)
    fx.spans.set(span.id, f)
    fx._sf.pop(span.id, None)


def set_exact_time(ctx: VerbContext, span: EventSpan, exact: bool, fx: Facts) -> None:
    f = fx.span(span.id)
    f.exact_time = span.exact_time = bool(exact)
    fx.spans.set(span.id, f)
    fx._sf.pop(span.id, None)


# ----------------------------------------------------------------------------
# Finding plan items (ids first; an exact unique title as the fallback)
# ----------------------------------------------------------------------------

def candidates(plan: DayPlan, limit: int = 5) -> List[Dict[str, Any]]:
    return [{"id": f"p:{s.id}", "title": s.title, "start": fmt_hhmm(s.start_dt)}
            for s in plan.spans if not s.shown_only][:limit]


def find_span(ctx: VerbContext, ref: str, plans: Dict[date, DayPlan]) -> Tuple[EventSpan, DayPlan]:
    """Resolve `p:<id>`, `l:<line id>` (the plan item linked to that line) or an exact unique title."""
    ref = str(ref or "").strip()
    if not ref:
        raise bad("Missing item reference.")
    prefix, raw = strip_prefix(ref)
    ordered = [plans[d] for d in sorted(plans)]
    if prefix == "l":
        hits = [(s, p) for p in ordered for s in p.spans if s.task_id == raw and not s.shown_only]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise VerbError(ERR_AMBIGUOUS_TITLE, f"More than one plan item is linked to {ref}; pass the p:... id.",
                            candidates=[{"id": f"p:{s.id}", "title": s.title, "start": fmt_hhmm(s.start_dt)}
                                        for s, _ in hits[:5]])
        raise VerbError(ERR_UNKNOWN_ID, f"No plan item is linked to {ref}.", candidates=candidates(ordered[0]) if ordered else [])
    first_err: Optional[VerbError] = None
    for plan in ordered:
        try:
            return ops.resolve_span(plan, ref), plan
        except VerbError as e:
            if e.code == ERR_AMBIGUOUS_TITLE:
                raise
            first_err = first_err or e
    if prefix in ("p", ""):
        db_span = ctx.scheduler.state_db.get_span(raw)
        if db_span is not None:
            day = span_day(ctx, db_span)
            plan = plans.get(day) or ctx.scheduler.build_day_plan(day)[0]
            plans[day] = plan
            return next((s for s in plan.spans if s.id == db_span.id), db_span), plan
    raise first_err or VerbError(ERR_UNKNOWN_ID, f"No plan item {ref!r}.")


# ----------------------------------------------------------------------------
# The list notes: an index of lines with their stable ids, roles and origin
# ----------------------------------------------------------------------------

class _NoBegin:
    """A scoped connection that ignores an explicit BEGIN: the verb scope already holds the transaction."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def execute(self, sql: str, params: Any = ()) -> Any:
        if str(sql).strip().upper().startswith("BEGIN"):
            return None
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class _InScopeDb:
    """The state database as `ItemIds` sees it inside a verb scope (its own BEGIN IMMEDIATE becomes a no-op)."""

    def __init__(self, db: Any) -> None:
        self._db = db
        self.db_path = db.db_path

    def _get_connection(self) -> Any:
        import contextlib

        @contextlib.contextmanager
        def cm() -> Any:
            with self._db._get_connection() as conn:
                yield _NoBegin(conn)
        return cm()


def _ids(db: Any) -> Any:
    """`ItemIds` over the scope's connection. Its tables are created inside the call's own transaction every time:
    a read or dry run rolls that back, so the class's per-process "tables exist" cache is cleared afterwards."""
    from thirties_core.item_ids import SCHEMA, ItemIds

    proxy = _InScopeDb(db)
    with proxy._get_connection() as conn:
        conn.executescript(SCHEMA)
    scope = active_scope()
    if scope is not None and (not scope.is_write or scope.dry_run):
        ItemIds._ready.discard(str(db.db_path))
    return ItemIds(proxy)


def follow_ids(db: Any, notes: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """Stable line ids per note (`item_ids`), usable inside a verb scope."""
    if not notes:
        return {}
    out = _ids(db).follow(notes)
    scope = active_scope()
    if scope is not None and (not scope.is_write or scope.dry_run):
        from thirties_core.item_ids import ItemIds

        ItemIds._ready.discard(str(db.db_path))
    return out


def reserve_id(db: Any, note_id: str, text: str) -> str:
    return _ids(db).reserve(note_id, text)


@dataclass
class LineInfo:
    note_id: str
    note_title: str
    idx: int            # index in the note's body lines
    id: str             # stable 16-hex item id
    text: str
    done: bool
    indent: int
    path: List[str] = field(default_factory=list)  # headings and parent lines above it
    role: str = ""

    @property
    def ref(self) -> str:
        return f"l:{self.id}"


class NoteIndex:
    """The user's list notes as the app reads them (ignored notes never appear), with a line id for every
    checklist line (`item_ids`), each note's role, and which lines are on which note."""

    def __init__(self, ctx: VerbContext, *, bodies: Optional[Dict[str, str]] = None) -> None:
        from thirties_core.lists import ListCatalog

        self.ctx = ctx
        self.db = ctx.scheduler.state_db
        self.catalog = ListCatalog(self.db)
        self.roles: Dict[str, Dict[str, str]] = {}
        try:
            self.roles = self.catalog.roles()
        except Exception as e:  # records unreadable: nothing from the lists is shown
            logger.warning("list roles unreadable: %s", e)
        self.ignored = {nid for nid, row in self.roles.items() if row.get("role") == "ignore"}
        notes: List[Dict[str, Any]] = []
        engine = ctx.joplin_engine
        if engine is not None:
            try:
                notes = [dict(n) for n in (engine.fetch_active_notes() or []) if n.get("id") not in self.ignored]
            except Exception as e:
                logger.warning("notes unreadable: %s", e)
        self.notes: Dict[str, Dict[str, Any]] = {str(n["id"]): n for n in notes if n.get("id")}
        # a note as it stands including earlier staged edits in this call
        scope = active_scope()
        st = scope.staging_writer if scope is not None else None
        if st is not None:
            for nid, sn in st.notes.items():
                if nid in self.notes:
                    self.notes[nid]["body"] = sn.after_body
        if bodies:
            for nid, b in bodies.items():
                if nid in self.notes:
                    self.notes[nid]["body"] = b
        try:
            followed = follow_ids(self.db, list(self.notes.values()))
        except Exception as e:
            logger.warning("item ids unavailable: %s", e)
            followed = {}
        self.lines: List[LineInfo] = []
        self.by_id: Dict[str, LineInfo] = {}
        for nid, note in self.notes.items():
            ids = followed.get(nid, [])
            self._parse(nid, note, ids)

    def _parse(self, nid: str, note: Dict[str, Any], ids: List[str]) -> None:
        body = str(note.get("body") or "")
        role = (self.roles.get(nid) or {}).get("role", "")
        heading = ""
        stack: List[Tuple[int, str]] = []
        k = 0
        for i, line in enumerate(body.split("\n")):
            h = HEADING_REGEX.match(line)
            if h:
                heading = h.group(1).strip()
                stack = []
                continue
            m = CHECKBOX_REGEX.match(line)
            done = False
            if not m:
                m = DONE_CHECKBOX_REGEX.match(line)
                done = bool(m)
            if not m:
                continue
            indent = len(m.group(1).replace("\t", "    "))
            while stack and stack[-1][0] >= indent:
                stack.pop()
            path = ([heading] if heading else []) + [t for _, t in stack]
            lid = ids[k] if k < len(ids) else ""
            k += 1
            info = LineInfo(nid, str(note.get("title") or ""), i, lid, m.group(2).strip(), done, indent, path, role)
            self.lines.append(info)
            if lid:
                self.by_id[lid] = info
            stack.append((indent, info.text))

    def line(self, raw_id: str) -> Optional[LineInfo]:
        return self.by_id.get(raw_id)

    def note_ref(self, ref: str) -> Dict[str, Any]:
        """`n:<id>`, an id or an exact unique title; ignored notes never resolve."""
        key = str(ref or "").strip()
        if key.startswith("n:"):
            key = key[2:]
        if key in self.notes:
            return self.notes[key]
        found = [n for n in self.notes.values() if str(n.get("title", "")).strip().lower() == key.lower()]
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            raise VerbError(ERR_AMBIGUOUS_TITLE, f"More than one list is called {ref!r}; pass its n:... id.",
                            candidates=[{"id": f"n:{n['id']}", "title": n.get("title", "")} for n in found[:5]])
        raise VerbError(ERR_UNKNOWN_ID, f"No list {ref!r}.",
                        candidates=[{"id": f"n:{n['id']}", "title": n.get("title", "")}
                                    for n in list(self.notes.values())[:5]])

    def role_note(self, role: str) -> Optional[Dict[str, Any]]:
        for nid, row in self.roles.items():
            if row.get("role") == role and nid in self.notes:
                return self.notes[nid]
        return None

    def origin(self, info: LineInfo) -> str:
        return origin_of(self.db, info.id, info.note_id, info.text)


def resolve_line(index: NoteIndex, ref: str) -> LineInfo:
    prefix, raw = strip_prefix(ref)
    info = index.line(raw) if prefix in ("l", "") else None
    if info is None:
        raise VerbError(ERR_UNKNOWN_ID, f"No list line {ref!r} (ignored lists are never read).")
    return info


# ----------------------------------------------------------------------------
# Staging Joplin writes (the scope's staged writer; delivered after the database commits)
# ----------------------------------------------------------------------------

def joplin_allowed() -> bool:
    scope = active_scope()
    st = scope.staging_writer if scope is not None else None
    return bool(st is not None and st.allowed)


def note_body(ctx: VerbContext, note_id: str) -> Tuple[str, str]:
    """(title, body) of a note as this call sees it, including earlier staged edits."""
    scope = active_scope()
    st = scope.staging_writer if scope is not None else None
    if st is not None:
        if note_id in st.notes:
            return st.notes[note_id].title, st.notes[note_id].after_body
        shadow = getattr(st, "_shadow_api", None)
        got = shadow.get_note(note_id) if shadow is not None else None
        if got:
            return str(got.get("title") or ""), str(got.get("body") or "")
    index_note = (ctx.joplin_engine.fetch_active_notes() if ctx.joplin_engine is not None else []) or []
    for n in index_note:
        if str(n.get("id") or "") == note_id:
            return str(n.get("title") or ""), str(n.get("body") or "")
    return "", ""


def stage_op(ctx: VerbContext, op: Dict[str, Any], *, because: str = "") -> bool:
    """Stage one Joplin write through the scope's writer: it runs the real op against a shadow of the notes (so the
    report and undo see the exact before/after) and delivers it after the database commits. Returns False when
    Joplin writes are off. A write that cannot apply is refused (`would_corrupt_note`)."""
    scope = active_scope()
    st = scope.staging_writer if scope is not None else None
    if st is None or not st.allowed:
        return False
    try:
        state, _msg = st.submit(op)
    except VerbError:
        raise
    except Exception as e:  # shadow rejected the write: refuse cleanly, leave storage untouched
        raise VerbError("would_corrupt_note", f"The list change could not be prepared ({type(e).__name__}: {e}).")
    if state != "done":
        return False
    nid = str(op.get("note_id") or "")
    if because and nid:
        scope.tag_reason(f"n:{nid}", because)
    return True


def stage_tick(ctx: VerbContext, note_id: str, title: str, *, because: str, ticked: bool = True) -> bool:
    """Toggle the first matching checkbox for `title` in a note; False if absent."""
    from thirties_core import note_edits as ne
    from thirties_core.joplin_writeback import check_off

    _, body = note_body(ctx, note_id)
    if ticked:
        if check_off(body, title, 0) is None:
            return False
        op = {"op": "complete", "is_checkbox_item": True, "note_id": note_id, "title": title, "occurrence": 0}
    else:
        if ne.find_item(body.splitlines(), title, 0, ticked_only=True) is None:
            return False
        op = {"op": "untick", "note_id": note_id, "title": title, "occurrence": 0}
    return stage_op(ctx, op, because=because)


def stage_remove(ctx: VerbContext, note_id: str, title: str, *, because: str, state: str = "open") -> bool:
    from thirties_core.joplin_writeback import remove_item

    _, body = note_body(ctx, note_id)
    if remove_item(body, title, 0, state) is None:
        return False
    return stage_op(ctx, {"op": "remove", "note_id": note_id, "title": title, "occurrence": 0, "state": state},
                    because=because)


def stage_add(ctx: VerbContext, note_id: str, title: str, *, because: str, section: Optional[str] = None) -> bool:
    return stage_op(ctx, {"op": "add_task", "note_id": note_id, "title": title, "section": section}, because=because)


def if_time_day(ctx: VerbContext, today: date) -> date:
    """The day a line put under "If there's time" now is for: today, or the coming day before its sunrise."""
    return max(today, day_for(ctx.scheduler.state_db, gen_of(ctx), now_of(ctx)))


def stage_if_time(ctx: VerbContext, index: NoteIndex, title: str, today: date, *, because: str) -> Tuple[bool, bool]:
    """Put a line under the Today note's "If there's time" for today: (it's there, a line was added). One there already
    from an earlier day becomes today's (if_time_days.py)."""
    from thirties_core.if_time_days import IfTimeDays

    nid = str(index.role_note("today")["id"])
    _, body = note_body(ctx, nid)
    there = norm(title) in {norm(t) for t in open_line_titles(body, section=IF_TIME_HEADING)}
    if not there and not stage_add(ctx, nid, title, because=because, section=IF_TIME_HEADING):
        return False, False
    IfTimeDays(ctx.scheduler.state_db).stamp(if_time_day(ctx, today), [title], {"id": nid, "body": body})
    return True, not there


def has_open_line(ctx: VerbContext, note_id: str, title: str, *, section: Optional[str] = None) -> bool:
    _, body = note_body(ctx, note_id)
    want = norm(title)
    inside = section is None
    for line in body.splitlines():
        h = HEADING_REGEX.match(line)
        if h:
            if section is not None:
                inside = h.group(1).strip().rstrip(":").lower() == section.lower()
            continue
        m = CHECKBOX_REGEX.match(line)
        if m and inside and not m.group(1) and norm(m.group(2)) == want:
            return True
    return False


def open_line_titles(body: str, *, section: Optional[str] = None, nested: bool = False) -> List[str]:
    """Open checklist lines (top-level only, unless `nested`), optionally only those under one heading."""
    out: List[str] = []
    inside = section is None
    for line in (body or "").splitlines():
        h = HEADING_REGEX.match(line)
        if h:
            if section is not None:
                inside = h.group(1).strip().rstrip(":").lower() == section.lower()
            continue
        m = CHECKBOX_REGEX.match(line)
        if m and inside and (nested or not m.group(1)):
            out.append(m.group(2).strip())
    return out


# ----------------------------------------------------------------------------
# Today-note copies (the Today note mirrors what is on today's plan)
# ----------------------------------------------------------------------------

def today_note_id(ctx: VerbContext, index: Optional[NoteIndex] = None) -> str:
    idx = index or NoteIndex(ctx)
    note = idx.role_note("today")
    return str(note["id"]) if note else ""


def today_add_copy(ctx: VerbContext, span: EventSpan, index: NoteIndex, undo_id: str, notes: List[str], *,
                   home: Optional[LineInfo] = None) -> None:
    """Copy a plan item onto the Today note (the app's own line). Skipped for Work/Sleep/calendar events, a line that
    already lives on Today, and a copy that is already there. If an open line for it sits under 'If there's time',
    promote it out of that heading into the timed part of Today."""
    if is_envelope(span) or is_calendar(span):
        return
    note = index.role_note("today")
    if note is None:
        notes.append("No Today note: the item was not copied to Today.")
        return
    nid = str(note["id"])
    _, body = note_body(ctx, nid)
    want_names = {norm(span.title)}
    if home is not None and home.note_id == nid:
        want_names.add(norm(home.text))
    if_time_line = next((t for t in open_line_titles(body, section=IF_TIME_HEADING)
                         if norm(t) in want_names), None)
    if if_time_line is not None:
        # Count matching open top-level lines before the If there's time copy: if one already sits in the timed part
        # of Today, drop the leftover If there's time duplicate; otherwise move the line up to the timed section.
        all_open = [t for t in open_line_titles(body) if norm(t) == norm(if_time_line)]
        if_time_count = sum(1 for t in open_line_titles(body, section=IF_TIME_HEADING)
                            if norm(t) == norm(if_time_line))
        earlier = len(all_open) - if_time_count
        if earlier > 0:
            op = {"op": "remove", "note_id": nid, "title": if_time_line, "occurrence": earlier, "state": "open"}
        else:
            op = {"op": "move", "note_id": nid, "to_note_id": nid, "title": if_time_line,
                  "section": "", "open_only": True}
        if not stage_op(ctx, op, because="today_copy"):
            notes.append("Joplin writeback disabled in Preferences; If there's time line stayed under its heading.")
        else:
            from thirties_core.if_time_days import IfTimeDays
            IfTimeDays(ctx.scheduler.state_db).clear([if_time_line])
            if home is not None and home.note_id != nid:
                try:
                    from thirties_core.today import TodayLinks

                    TodayLinks(ctx.scheduler.state_db).link(
                        if_time_line,
                        TaskItem(id=home.id, source_notebook="", title=home.text, is_checkbox_item=True,
                                 parent_note_id=home.note_id, parent_note_title=home.note_title),
                        updated_at=stamp_of(ctx),
                    )
                except Exception as e:
                    logger.debug("today copy link skipped: %s", e)
        return
    if home is not None and home.note_id == note["id"]:
        return
    if has_open_line(ctx, nid, span.title):
        if home is not None:  # typed on Today already: that line and the one on its list are one item
            link_today_twin(ctx, span.title, home.id, home.note_id, home.note_title, home.text)
        return
    if not stage_add(ctx, nid, span.title, because="today_copy"):
        notes.append("Joplin writeback disabled in Preferences; Today twin skipped.")
        return
    db = ctx.scheduler.state_db
    try:
        lid = reserve_id(db, nid, span.title)
        mark_app_written(db, lid, nid, span.title, undo_id=undo_id or None, at=stamp_of(ctx))
        from thirties_core.carry import note_added_today
        note_added_today(db, today_of(ctx, now_of(ctx)), [span.title])
        if home is not None:
            from thirties_core.today import TodayLinks

            TodayLinks(db).link(span.title, TaskItem(id=home.id, source_notebook="", title=home.text,
                                                    is_checkbox_item=True, parent_note_id=home.note_id,
                                                    parent_note_title=home.note_title), updated_at=stamp_of(ctx))
    except Exception as e:  # the copy itself landed; its bookkeeping must not undo it
        logger.debug("today copy bookkeeping skipped: %s", e)


def link_today_twin(ctx: VerbContext, today_title: str, home_id: str, note_id: str, note_title: str,
                    text: str) -> None:
    """Link a line already open on Today to its copy on a list, so ticking one ticks the other. A link the line
    already has stays."""
    try:
        from thirties_core.today import TodayLinks

        links = TodayLinks(ctx.scheduler.state_db)
        if links.home_of(today_title) is None:
            links.link(today_title, TaskItem(id=home_id, source_notebook="", title=text, is_checkbox_item=True,
                                             parent_note_id=note_id, parent_note_title=note_title),
                       updated_at=stamp_of(ctx))
    except Exception as e:  # the line itself is written; its bookkeeping must not undo it
        logger.debug("today twin link skipped: %s", e)


def today_line_for(ctx: VerbContext, span: EventSpan, index: NoteIndex) -> Optional[str]:
    """The text of the open Today line that stands for this plan item, if any (its link first, then its title)."""
    note = index.role_note("today")
    if note is None:
        return None
    _, body = note_body(ctx, str(note["id"]))
    opens = open_line_titles(body, nested=True)  # a routine's steps sit nested under the routine's line
    wanted: List[str] = []
    try:
        from thirties_core.today import TodayLinks

        linked = TodayLinks(ctx.scheduler.state_db).today_title_of(span.task_id) if span.task_id else None
        if linked:
            wanted.append(linked.strip().lower())
    except Exception:
        pass
    wanted.append(span.title.strip().lower())
    for w in wanted:
        hit = next((t for t in opens if t.strip().lower() == w), None)
        if hit is not None:
            return hit
    return None


def today_remove_copy(ctx: VerbContext, span: EventSpan, index: NoteIndex, notes: List[str]) -> Optional[str]:
    """Drop a span's open Today checkbox; returns its text if removed."""
    note = index.role_note("today")
    if note is None:
        return None
    text = today_line_for(ctx, span, index)
    if text is None:
        return None
    if not stage_remove(ctx, str(note["id"]), text, because="today_copy"):
        if not joplin_allowed():
            notes.append("Joplin writeback disabled in Preferences; Today twin kept.")
        return None
    try:
        from thirties_core.today import TodayLinks

        TodayLinks(ctx.scheduler.state_db).unlink(text)
    except Exception:
        pass
    return text


# ----------------------------------------------------------------------------
# Small arithmetic shared by the verbs
# ----------------------------------------------------------------------------

def length_of(span: EventSpan) -> timedelta:
    return span.end_dt - span.start_dt


def clip(window: Tuple[datetime, datetime], lo: datetime, hi: datetime) -> Optional[Tuple[datetime, datetime]]:
    a, b = max(window[0], lo), min(window[1], hi)
    return (a, b) if b > a else None


def first_fit(plan: DayPlan, length: timedelta, lo: datetime, hi: datetime, *, daylight: bool = False,
              ignore: Optional[set] = None, extra_busy: Optional[List[Tuple[datetime, datetime]]] = None
              ) -> Optional[datetime]:
    """Earliest start in [lo, hi) where `length` fits between planned items (in daylight if asked)."""
    stretches = ops.open_stretches(plan, lo, hi, ignore_ids=ignore)
    if extra_busy:
        cut: List[Tuple[datetime, datetime]] = []
        for st, en in stretches:
            pieces = [(st, en)]
            for bs, be in sorted(extra_busy):
                nxt: List[Tuple[datetime, datetime]] = []
                for ps, pe in pieces:
                    if be <= ps or bs >= pe:
                        nxt.append((ps, pe))
                        continue
                    if bs > ps:
                        nxt.append((ps, bs))
                    if be < pe:
                        nxt.append((be, pe))
                pieces = nxt
            cut.extend(pieces)
        stretches = cut
    for st, en in stretches:
        if daylight:
            c = clip((st, en), plan.sunrise, plan.sunset)
            if c is None:
                continue
            st, en = c
        if en - st >= length:
            return st
    return None


def describe_stretches(plan: DayPlan, lo: datetime, hi: datetime) -> List[Dict[str, Any]]:
    return [{"start": fmt_hhmm(a), "end": fmt_hhmm(b), "minutes": int((b - a).total_seconds() // 60)}
            for a, b in ops.open_stretches(plan, lo, hi)]


# ----------------------------------------------------------------------------
# What a plan item stands for on the lists
# ----------------------------------------------------------------------------

RELATIONS = ("direct", "session")


class SpanSources:
    """Which list lines or notes a plan item stands for, as `place` was told (`l:...` / `n:...` refs), and how:
    `direct` (doing it finishes them) or `session` (time on them; they stay open until finished explicitly).
    Lists aren't one-to-one with plan items: a block can be one line, a group of lines, a whole note, or a slice of
    a big item. Stored per span; the verb scope journals the rows, so undo takes them back."""

    _SCHEMA = ("CREATE TABLE IF NOT EXISTS span_sources (span_id TEXT PRIMARY KEY, refs TEXT NOT NULL DEFAULT '[]', "
               "relation TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '');")

    def __init__(self, db: Any) -> None:
        self.db = db
        with db._get_connection() as conn:
            conn.executescript(self._SCHEMA)

    def set(self, span_id: str, refs: List[str], relation: str, at: str = "") -> None:
        with self.db._get_connection() as conn:
            conn.execute("INSERT INTO span_sources (span_id, refs, relation, updated_at) VALUES (?, ?, ?, ?) "
                         "ON CONFLICT(span_id) DO UPDATE SET refs = excluded.refs, relation = excluded.relation, "
                         "updated_at = excluded.updated_at", (span_id, json.dumps(list(refs)), relation or "", at))

    def get(self, span_id: str) -> Optional[Dict[str, Any]]:
        with self.db._get_connection() as conn:
            row = conn.execute("SELECT refs, relation FROM span_sources WHERE span_id = ?", (span_id,)).fetchone()
        if row is None:
            return None
        try:
            refs = [str(r) for r in json.loads(row["refs"] or "[]")]
        except (TypeError, ValueError):
            refs = []
        return {"refs": refs, "relation": str(row["relation"] or "")}


def source_refs(value: Any) -> List[str]:
    """`source` as a list of refs: one `l:...` / `n:...` string or a list of them."""
    raw = [value] if isinstance(value, str) else value
    if not isinstance(raw, list) or not raw:
        raise bad("source takes an l:... or n:... ref, or a list of them.")
    out: List[str] = []
    for r in raw:
        ref = str(r).strip() if isinstance(r, str) else ""
        if not (ref.startswith("l:") or ref.startswith("n:")) or len(ref) < 3:
            raise bad(f"source refs are l:... (a list line) or n:... (a note), got {r!r}.")
        if ref not in out:
            out.append(ref)
    return out


def crossing_notes(index: NoteIndex, spans: Iterable[EventSpan]) -> List[str]:
    """A note for each of these items that runs across a half-hour line and shouldn't (half_hours.py). Their times
    stay as the call set them."""
    from thirties_core import half_hours
    from thirties_core.step_times import key as step_key

    steps = [ln for ln in index.lines if ln.role == "routine"]
    ids, titles = {ln.id for ln in steps}, {step_key(ln.text) for ln in steps}

    def is_step(s: EventSpan) -> bool:
        return (s.source == "routine" or str(s.id).startswith("routine-") or s.task_id in ids
                or step_key(s.title) in titles)
    return half_hours.notes(spans, is_step)


def work_overlaps(plan: DayPlan, span: EventSpan) -> List[str]:
    """A plain fact for each Work span this item overlaps (never a judgement on whether it belongs there)."""
    return [f"overlaps Work ({fmt_hhmm(w.start_dt)}-{fmt_hhmm(w.end_dt)})" for w in plan.as_happened().spans
            if w.id != span.id and w.category == SpanCategory.WORK and not w.shown_only
            and w.start_dt < span.end_dt and w.end_dt > span.start_dt]


def _persist(ctx: VerbContext, span: EventSpan) -> None:
    if span.source == "calendar":
        return
    ctx.scheduler.state_db.upsert_span(span, updated_at=stamp_of(ctx))


def _delete(ctx: VerbContext, span: EventSpan, plan: Optional[DayPlan]) -> None:
    if plan is not None:
        plan.spans = [s for s in plan.spans if s.id != span.id]
    if span.source != "calendar":
        ctx.scheduler.state_db.delete_span(span.id, updated_at=stamp_of(ctx))


def make_room(ctx: VerbContext, plan: DayPlan, anchor: EventSpan, fx: Facts, *, because: str = "make_room"
              ) -> List[EventSpan]:
    """Move ONLY flexible items (or ones tied to `anchor`) that overlap `anchor` to the first free stretch after it."""
    sleep_start = ops.sleep_start_of(plan)
    overlapping = sorted(
        [s for s in plan.spans if s.id != anchor.id and fx.movable(s, tied_to=anchor.id)
         and s.start_dt < anchor.end_dt and s.end_dt > anchor.start_dt],
        key=lambda s: s.start_dt)
    moved: List[EventSpan] = []
    cursor = anchor.end_dt
    for sp in overlapping:
        dur = sp.end_dt - sp.start_dt
        slot = next(((a, b) for a, b in ops.open_stretches(plan, cursor, sleep_start, ignore_ids={sp.id})
                     if b - a >= dur), None)
        if slot is None:
            continue  # unmoved; clash reported
        sp.start_dt, sp.end_dt = slot[0], slot[0] + dur
        tag(f"p:{sp.id}", because)
        _persist(ctx, sp)
        cursor = sp.end_dt
        moved.append(sp)
    return moved


def shift_followers(ctx: VerbContext, plan: DayPlan, fx: Facts, old_start: datetime, new_end: datetime,
                    delta: timedelta, *, exclude_id: str) -> Tuple[List[EventSpan], List[EventSpan]]:
    """Slide flexible items that start at/after `old_start` and before `new_end` later by `delta`, chain-wise. The
    slide stops at the first fixed, calendar, routine, started, placed-by-user or Sleep item. Returns (moved, left)
    where `left` ran into a barrier and stayed."""
    if delta <= timedelta(0):
        return [], []
    sleep_start = ops.sleep_start_of(plan)
    chain = sorted([s for s in plan.spans if s.id != exclude_id and not s.shown_only
                    and s.start_dt >= old_start and s.status != SpanStatus.SKIPPED], key=lambda s: s.start_dt)
    moved: List[EventSpan] = []
    left: List[EventSpan] = []
    frontier = new_end
    for sp in chain:
        if sp.start_dt >= frontier:
            break
        if is_envelope(sp) and sp.category == SpanCategory.WORK:
            continue
        if not (fx.movable(sp) or fx.mark(sp) == "tied" and sp.status == SpanStatus.PLANNED and sp.category in PLANNABLE):
            break
        dur = sp.end_dt - sp.start_dt
        start = max(sp.start_dt + delta, frontier)
        end = start + dur
        barrier = end > sleep_start or any(
            o.id not in (sp.id, exclude_id) and not o.shown_only and o.status != SpanStatus.SKIPPED
            and not is_envelope(o) and not fx.movable(o) and o.start_dt < end and o.end_dt > start
            for o in plan.spans)
        if barrier:
            left.append(sp)
            break
        sp.start_dt, sp.end_dt = start, end
        tag(f"p:{sp.id}", "shift")
        _persist(ctx, sp)
        frontier = end
        moved.append(sp)
    return moved, left


def share_with_overlaps(ctx: VerbContext, plan: DayPlan, span: EventSpan, day: date, fx: Facts) -> List[EventSpan]:
    """overlap='share': record the pair day-scoped; refuse only when a stored `exclusive` fact says no."""
    sharing = [s for s in plan.spans if s.id != span.id and not s.shown_only and not is_envelope(s)
               and s.status not in (SpanStatus.SKIPPED, SpanStatus.DONE)
               and s.start_dt < span.end_dt and s.end_dt > span.start_dt]
    for other in sharing:
        for who in (span, other):
            if fx.lasting(who).exclusive and not is_calendar(who):
                raise bad(f"{who.title} is exclusive (it takes up its time): it can't share it. Use "
                          "overlap='make_room' or choose another time.")
    for other in sharing:
        ops.record_day_share(ctx.scheduler.state_db, day, span.id, other.id)
    return sharing


def _line_length(ctx: VerbContext, home: Optional[LineInfo], fx: Facts, title: str) -> Optional[int]:
    found = fx.store.get(home.text if home else title) or fx.store.get(title)
    return int(found.minutes) if found is not None and found.minutes else None


# ----------------------------------------------------------------------------
# place
# ----------------------------------------------------------------------------

def _routine_note_titles(index: NoteIndex) -> set:
    return {norm(n.get("title")) for nid, n in index.notes.items()
            if (index.roles.get(nid) or {}).get("role") == "routine"}


def _is_daily_or_routine(ctx: VerbContext, index: NoteIndex, title: str) -> bool:
    """True for routine titles (with or without steps) and routine steps (which belong to the day, not a backlog list)."""
    low = norm(title)
    if not low or low in _routine_note_titles(index):
        return True
    try:
        from thirties_core.routines import RoutineBook

        book = RoutineBook(ctx.scheduler.state_db)
        if any(norm(r.title) == low for r in book.own()):
            return True
        for nid, note in index.notes.items():
            if (index.roles.get(nid) or {}).get("role") != "routine":
                continue
            r = book.get(nid, str(note.get("title") or ""))
            if any(norm(step) == low for p in r.parts for step in p.get("items", [])):
                return True
        for info in index.lines:
            if info.role == "routine" and norm(info.text) == low:
                return True
    except Exception:
        pass
    return False


def _placement(ctx: VerbContext, index: NoteIndex):
    from thirties_core.placement_lists import DropBoxScopes, Placement

    return Placement(list(index.notes.values()), index.roles,
                     someday_sections=getattr(ctx.scheduler.config.joplin, "someday_sections", []),
                     scopes=DropBoxScopes(ctx.scheduler.state_db).all(), db=ctx.scheduler.state_db)


def _named_home(ctx: VerbContext, index: NoteIndex, ref: str, title: str) -> Tuple[Dict[str, Any], Optional[str]]:
    """The list `place` was told to file a new task on, and the section of it."""
    from thirties_core.assistant_tools import ToolError

    note = index.note_ref(ref)
    placement = _placement(ctx, index)
    why = placement.refusal(note)
    if why:
        raise bad(why)
    try:
        where, _ = placement.choose_section(note, None, title, dated=True)
    except ToolError as e:
        raise bad(str(e)) from e
    return note, where


def _already_around(ctx: VerbContext, index: NoteIndex, title: str) -> bool:
    """True when this isn't a new task: it's on Today already, or waiting in the pool of leftovers."""
    from thirties_core.carry import OpenPool

    low = norm(title)
    return any(i.role == "today" and norm(i.text) == low for i in index.lines) \
        or any(norm(t) == low for t in OpenPool(ctx.scheduler.state_db).all())


def ensure_home_line(ctx: VerbContext, title: str, index: NoteIndex, undo_id: str, notes: List[str],
                     into: str = "") -> Optional[LineInfo]:
    """Give a brand-new task a home list line before copying it to Today: on the list named in ``into``, else on a
    drop box explicitly set to cover everything (never another list the assistant didn't name).
    Reuses an existing open line on a non-Today list when one already matches by title."""
    if _is_daily_or_routine(ctx, index, title):
        return None
    low = norm(title)
    for info in index.lines:
        if not info.done and info.role not in ("today", "routine", "ignore") and norm(info.text) == low:
            return info
    if into:
        dest, where = _named_home(ctx, index, into, title)
    else:
        dest, where = _placement(ctx, index).dropbox_for(), None
    if dest is None:
        return None
    dest_nid = str(dest["id"])
    dest_title = str(dest.get("title") or "Drop Box")
    role = (index.roles.get(dest_nid) or {}).get("role", "")
    if not has_open_line(ctx, dest_nid, title):
        op = {"op": "add_task", "note_id": dest_nid, "title": title}
        if into:
            op["place"] = where
        if not stage_op(ctx, op, because="home_list"):
            return None
        notes.append(f"Added {title} to {dest_title} so it has a home list.")
    db = ctx.scheduler.state_db
    lid = reserve_id(db, dest_nid, title)
    try:
        mark_app_written(db, lid, dest_nid, title, undo_id=undo_id or None, at=stamp_of(ctx))
    except Exception as e:
        logger.debug("home line provenance skipped: %s", e)
    return LineInfo(dest_nid, dest_title, -1, lid, title, False, 0, [], role)


def v_place(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    db = ctx.scheduler.state_db
    title_arg, line_arg = (args.get("title") or "").strip(), args.get("line")
    refs = source_refs(args["source"]) if args.get("source") is not None else []
    relation = args.get("relation") or ""
    if refs and line_arg:
        raise bad("Give line or source, not both.")
    one_line = len(refs) == 1 and refs[0].startswith("l:")
    if refs and not one_line and not title_arg:
        raise bad("A source of several lines or a whole note needs title (what the block is called).")
    if not refs and bool(title_arg) == bool(line_arg):
        raise bad("Specify either title or line (not both).")
    into = str(args.get("note") or "").strip()
    if into and (refs or line_arg):
        raise bad("note names the list for a new title; leave it out with line or source.")
    if into and args.get("category") == "activity":
        raise bad("note files a task on a list; an activity has no list line.")
    now = now_of(ctx)
    today = today_of(ctx, now)
    day = parse_day(args.get("day"), today)
    plans = prime(ctx, day)
    plan = plans[day]
    fx = Facts(ctx)
    index = NoteIndex(ctx)
    notes: List[str] = []
    when = args.get("when") or "at"
    overlap = args["overlap"]
    placed_by = args.get("placed_by") or "assistant"

    home: Optional[LineInfo] = None
    stored_refs: List[str] = []
    for ref in refs:  # every ref must resolve (ignored notes never do)
        if ref.startswith("l:"):
            stored_refs.append(resolve_line(index, ref).ref)
        else:
            stored_refs.append(f"n:{index.note_ref(ref)['id']}")
    if one_line:
        line_arg = refs[0]
    if line_arg:
        home = resolve_line(index, line_arg)
        title = title_arg if refs and title_arg else home.text
        task_id: Optional[str] = home.id
        existing = next((s for s in plan.spans if s.task_id == home.id and not s.shown_only
                         and s.status != SpanStatus.SKIPPED), None)
        if existing is not None and relation != "session":
            raise VerbError(ERR_DUPLICATE, f"{home.ref} is already planned on {day.isoformat()}.",
                            details={"existing": f"p:{existing.id}", "start": fmt_hhmm(existing.start_dt)})
        if relation and not stored_refs:
            stored_refs = [home.ref]
        cat_arg = args.get("category") or "task"
    else:
        title, task_id = title_arg, None
        # Ephemeral one-day activities (meals, breaks) default to "activity" and need no home list.
        # Only items marked category="task" (or given a list, or placed under "If there's time") get a home line.
        cat_arg = args.get("category") or ("task" if into or when == "if_time" else "activity")
        if not refs and cat_arg == "task" and (into or args.get("today_line", True)):
            home = ensure_home_line(ctx, title, index, undo_id, notes, into)
            if home is not None:
                task_id = home.id
            elif not into and joplin_allowed() and not _is_daily_or_routine(ctx, index, title) \
                    and not _already_around(ctx, index, title):
                choices = _placement(ctx, index).home_choices()
                if choices:
                    raise bad(f"{title} is a new task with no list. Call place again with note set to the list it "
                              "belongs on; don't ask the user first. If none fits well, use that notebook's drop box "
                              "or the closest general list. A drop box takes only things from its own notebook. "
                              f"Lists: {choices}.")
            elif not into and joplin_allowed() and not _is_daily_or_routine(ctx, index, title) \
                    and any(i.role == "today" and norm(i.text) == norm(title) for i in index.lines):
                choices = _placement(ctx, index).home_choices()  # typed straight on Today: still nowhere else
                if choices:
                    notes.append(f"{title} has no list yet: file it with lists(op='add') on the fitting list, "
                                 f"without asking first. A drop box takes only things from its own notebook. "
                                 f"Lists: {choices}.")
    category = SpanCategory(cat_arg)
    if norm(title) in _routine_note_titles(index):
        notes.append(f"{title} is a routine; routine(op=place) places its steps.")

    # --- if there's time: a line under the heading, no plan item ---
    if when == "if_time":
        return _place_if_time(ctx, plan, day, today, title, home, index, undo_id, notes)

    # --- how long ---
    if args.get("end"):
        length = None
    elif args.get("minutes"):
        length = timedelta(minutes=parse_minutes(args["minutes"]))
    else:
        usual = _line_length(ctx, home, fx, title)
        length = timedelta(minutes=usual or DEFAULT_MINUTES)

    if when == "at":
        if not args.get("start"):
            raise bad("when='at' needs start.")
        start_dt = time_on(args["start"], plan, now)
        end_dt = end_on(args["end"], plan, start_dt, now) if args.get("end") else start_dt + length
        early = early_note(plan, start_dt, now if day == today else None)
        if early:
            notes.append(early)
        if end_dt <= start_dt:
            raise bad("end must be after start.")
    else:  # anywhere
        if length is None:
            raise bad("when='anywhere' takes minutes (its length), not end.")
        sleep_start = ops.sleep_start_of(plan)
        if args.get("after"):
            lo = time_on(args["after"], plan, now)
        elif day == today and plan.holds(now):
            lo = max(thirty_ceil(now), plan.begins)
        else:
            lo = plan.begins
        hi = end_on(args["before"], plan, lo, now) if args.get("before") else sleep_start
        start_dt = first_fit(plan, length, lo, hi, daylight=bool(args.get("daylight")))
        if start_dt is None:
            raise bad("Nothing fits that long in that window.",
                      details={"free": describe_stretches(plan, lo, hi)})
        end_dt = start_dt + length

    span = EventSpan(new_span_id(), title, start_dt, end_dt, category, source="user", task_id=task_id)
    sharing: List[EventSpan] = []
    if overlap == "share":
        sharing = share_with_overlaps(ctx, plan, span, day, fx)
    plan.spans.append(span)
    plan.spans.sort(key=lambda s: s.start_dt)
    if placed_by == "user" and when == "at":
        span.given_start = start_dt
        if args.get("end"):
            span.given_end = end_dt
    _persist(ctx, span)
    if stored_refs or relation:
        SpanSources(db).set(span.id, stored_refs, relation, stamp_of(ctx))
    if args.get("fixed"):
        set_fixed(ctx, span, True, fx)
    if args.get("exact_time"):
        set_exact_time(ctx, span, True, fx)
    if placed_by == "user":
        mark_user_placed(ctx, span, day)
    moved: List[EventSpan] = []
    if overlap == "make_room":
        moved = make_room(ctx, plan, span, fx)
        left = [s for s in plan.spans if s.id != span.id and not s.shown_only and not is_envelope(s)
                and s.status == SpanStatus.PLANNED and s.start_dt < span.end_dt and s.end_dt > span.start_dt]
        if left:
            notes.append("Not moved (fixed, calendar, routine, started, placed by the user, or no room): "
                         + ", ".join(s.title for s in left) + ".")
    if args.get("today_line", True) and day == today:
        today_add_copy(ctx, span, index, undo_id, notes, home=home)
        # Only brains that can pass category="task" vs "activity" mark unhomed activities as ephemeral;
        # Gemma's emit hint has no category yet, so its uncategorized items keep the old safe carry behaviour.
        if home is None and not refs and category == SpanCategory.ACTIVITY and (
            ctx.brain != "gemma" or args.get("category") == "activity"
        ):
            from thirties_core.carry import note_ephemeral_today
            note_ephemeral_today(db, day, [title])
    if day >= today:
        from thirties_core.carry import clear_from_open_pool
        clear_from_open_pool(db, titles=[title] + ([home.text] if home is not None else []), task_id=task_id or "")
    if sharing:
        notes.append("Shares time with: " + ", ".join(s.title for s in sharing) + ".")
    notes.extend(work_overlaps(plan, span))
    notes.extend(crossing_notes(index, [span] + moved))
    return {"notes": notes, "extra_conflicts": [], "not_done": []}


def _place_if_time(ctx: VerbContext, plan: DayPlan, day: date, today: date, title: str, home: Optional[LineInfo],
                   index: NoteIndex, undo_id: str, notes: List[str]) -> Dict[str, Any]:
    if day >= today:
        from thirties_core.carry import clear_from_open_pool
        clear_from_open_pool(ctx.scheduler.state_db, titles=[title] + ([home.text] if home is not None else []),
                             task_id=home.id if home is not None else "")
    if day == today:
        note = index.role_note("today")
        if note is None:
            raise bad("Missing Today note for the 'If there's time' section.")
        nid = str(note["id"])
        db = ctx.scheduler.state_db
        from thirties_core.if_time_days import days_of, key
        put_for = if_time_day(ctx, today)
        already = days_of(db, gen_of(ctx), note, today, remember=False).get(key(title)) == put_for
        there, added = stage_if_time(ctx, index, title, today, because="named")
        if not there:
            notes.append("Joplin changes are off in Preferences: nothing was written.")
            return {"notes": notes}
        if already and not added:
            notes.append(f"{title} is already under If there's time.")
            return {"notes": notes}
        try:
            if added:
                lid = reserve_id(db, nid, title)
                mark_app_written(db, lid, nid, title, undo_id=undo_id or None, at=stamp_of(ctx))
            from thirties_core.carry import note_added_today
            for d in {today, put_for}:
                note_added_today(db, d, [title])
            if home is not None and home.note_id != nid:
                from thirties_core.today import TodayLinks

                TodayLinks(db).link(title, TaskItem(id=home.id, source_notebook="", title=home.text,
                                                    is_checkbox_item=True, parent_note_id=home.note_id,
                                                    parent_note_title=home.note_title), updated_at=stamp_of(ctx))
        except Exception as e:
            logger.debug("if-time bookkeeping skipped: %s", e)
    elif day > today:
        from thirties_core.day_lists import AheadLists

        AheadLists(ctx.scheduler.state_db).add(day, title, _home_task(home))
    else:
        raise bad("That day is over.")
    return {"notes": notes}


def _home_task(home: Optional[LineInfo]) -> Optional[TaskItem]:
    if home is None:
        return None
    return TaskItem(id=home.id, source_notebook="", title=home.text, is_checkbox_item=True,
                    parent_note_id=home.note_id, parent_note_title=home.note_title)


# ----------------------------------------------------------------------------
# change
# ----------------------------------------------------------------------------

def v_change(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    now = now_of(ctx)
    today = today_of(ctx, now)
    dest_day = parse_day(args["day"], today) if args.get("day") else None
    refs = [args["item"]] + ([args["swap_with"]] if args.get("swap_with") else [])
    plans = prime(ctx, *days_for_refs(ctx, refs, today), *([dest_day] if dest_day else []))
    fx = Facts(ctx)
    index = NoteIndex(ctx)
    notes: List[str] = []
    span, src_plan = find_span(ctx, args["item"], plans)
    if span.is_envelope and ctx.message:
        from thirties_core.plan_tools import ENVELOPE_WORDS_RE  # noqa: PLC0415
        if not ENVELOPE_WORDS_RE.search(ctx.message):
            raise VerbError(ERR_NOT_ALLOWED,
                            f"{span.title} only changes when the user talks about it; "
                            f"leave {span.title} as it is and fit everything around it.")
    src_day = src_plan.target_date
    followers = args.get("followers") or "stay"
    placed_by = args.get("placed_by")
    old_start, old_end = span.start_dt, span.end_dt

    # --- swap ---
    if args.get("swap_with"):
        other, other_plan = find_span(ctx, args["swap_with"], plans)
        if other.id == span.id:
            raise bad("Both refs point to the same span.")
        for s in (span, other):
            if is_calendar(s):
                raise VerbError(ERR_UNSUPPORTED, f"{s.title} is a calendar event and can't be swapped.")
        _swap(ctx, span, other, src_plan, fx)
        if placed_by == "user":
            for s in (span, other):
                mark_user_placed(ctx, s, src_day)
        return {"notes": notes + crossing_notes(index, [span, other])}

    plan_for_times = plans.get(dest_day) if dest_day else src_plan
    if plan_for_times is None:
        plan_for_times = src_plan
    length = span.end_dt - span.start_dt
    explicit_start = bool(args.get("start"))
    if args.get("start"):
        new_start = parse_time(args["start"], plan_for_times.day_start) if span.category == SpanCategory.SLEEP \
            else time_on(args["start"], plan_for_times, now)
        early = early_note(plan_for_times, new_start, now if (dest_day or src_day) == today else None)
        if early and not is_envelope(span):
            notes.append(early)
    elif dest_day and dest_day != src_day:
        new_start = time_on(span.start_dt.strftime("%H:%M"), plan_for_times, now)
    else:
        new_start = span.start_dt
    if args.get("end"):
        new_end = end_on(args["end"], plan_for_times, new_start, now)
        if new_end <= new_start and not explicit_start:
            new_end = new_end + timedelta(days=1)
    elif args.get("minutes"):
        new_end = new_start + timedelta(minutes=parse_minutes(args["minutes"]))
    elif explicit_start or (dest_day and dest_day != src_day):
        new_end = new_start + length
    else:
        new_end = span.end_dt
    if new_end <= new_start:
        raise bad("end must be after start.")

    if args.get("title") and args["title"].strip():
        span.title = args["title"].strip()
    span.start_dt, span.end_dt = new_start, new_end
    if placed_by == "user":
        if explicit_start:
            span.given_start = new_start
        if args.get("end"):
            span.given_end = new_end
    span.source = "user" if span.source != "calendar" else span.source
    moved_day = bool(dest_day and dest_day != src_day)
    if is_calendar(span):
        from thirties_core.calendar_move import MOVED as _CAL_MOVED
        from thirties_core.calendar_times import CalendarOwnTimes
        db = ctx.scheduler.state_db
        if moved_day and span.source_event_id and not span.shown_only and not span.tentative:
            copy = EventSpan(new_span_id(), span.title, new_start, new_end, SpanCategory.ACTIVITY,
                             source="user", source_event_id=span.source_event_id, notes=span.notes)
            copy.given_start, copy.given_end = new_start, new_end
            dest_plan = plans[dest_day]
            src_plan.spans = [s for s in src_plan.spans if s.id != span.id]
            dest_plan.spans.append(copy)
            dest_plan.spans.sort(key=lambda s: s.start_dt)
            db.upsert_span(copy, updated_at=stamp_of(ctx))
            db.set_event_decision(span.source_event_id, _CAL_MOVED)
            return {"notes": notes}
        else:
            new_s = new_start if explicit_start else None
            new_e = new_end if (args.get("end") or args.get("minutes")) else None
            if new_s is not None or new_e is not None:
                CalendarOwnTimes(db).set(span, new_s, new_e)
                if new_s is not None:
                    span.start_dt = span.given_start = new_s
                if new_e is not None:
                    span.end_dt = span.given_end = new_e
                return {"notes": notes}
            raise VerbError(ERR_UNSUPPORTED,
                            f"{span.title} is a calendar event; its time comes from the calendar.")
    if moved_day:
        src_plan.spans = [s for s in src_plan.spans if s.id != span.id]
        dest_plan = plans[dest_day]
        dest_plan.spans.append(span)
        dest_plan.spans.sort(key=lambda s: s.start_dt)
        plan = dest_plan
    else:
        plan = src_plan
        plan.spans.sort(key=lambda s: s.start_dt)
    _persist(ctx, span)
    if args.get("fixed") is not None:
        set_fixed(ctx, span, bool(args["fixed"]), fx)
    if args.get("exact_time") is not None:
        set_exact_time(ctx, span, bool(args["exact_time"]), fx)
    if placed_by == "user":
        mark_user_placed(ctx, span, plan.target_date)
    retimed = [span] if (span.start_dt, span.end_dt) != (old_start, old_end) else []
    if followers == "shift":
        if moved_day:
            notes.append("followers='shift' only applies on the item's own day; nothing slid.")
        else:
            moved, left = shift_followers(ctx, plan, fx, old_start, new_end, new_end - old_end, exclude_id=span.id)
            retimed += moved
            if left:
                notes.append("Halted at immovable span; untouched: " + ", ".join(s.title for s in left) + ".")
    elif followers == "make_room":
        retimed += make_room(ctx, plan, span, fx)
    notes.extend(crossing_notes(index, retimed))
    # --- the Today copy follows the item on or off today ---
    if moved_day:
        if src_day == today and dest_day != today:
            today_remove_copy(ctx, span, index, notes)
        elif dest_day == today and src_day != today:
            home = index.line(span.task_id) if span.task_id else None
            today_add_copy(ctx, span, index, undo_id, notes, home=home)
        if dest_day is not None and dest_day >= today:
            from thirties_core.carry import clear_from_open_pool
            clear_from_open_pool(ctx.scheduler.state_db, titles=[span.title], task_id=span.task_id or "")
    return {"notes": notes}


def _swap(ctx: VerbContext, a: EventSpan, b: EventSpan, plan: DayPlan, fx: Facts) -> None:
    a, b = sorted((a, b), key=lambda s: s.start_dt)
    a_len, b_len = a.end_dt - a.start_dt, b.end_dt - b.start_dt
    a_start, b_start = a.start_dt, b.start_dt
    if abs((b.start_dt - a.end_dt).total_seconds()) <= 60:  # back to back: b first, a right after, same stretch
        b.start_dt, b.end_dt = a_start, a_start + b_len
        a.start_dt, a.end_dt = b.end_dt, b.end_dt + a_len
    else:
        a.start_dt, a.end_dt = b_start, b_start + a_len
        b.start_dt, b.end_dt = a_start, a_start + b_len
    for s in (a, b):
        _persist(ctx, s)
    plan.spans.sort(key=lambda s: s.start_dt)


# ----------------------------------------------------------------------------
# take_off
# ----------------------------------------------------------------------------

def v_take_off(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    from thirties_core.carry import DROPPED, SOMEDAY, TODAY, WEEK, OpenPool, default_when, resolve_when
    from thirties_core.day_lists import AheadLists

    to = args["to"]
    items, rng = args.get("items"), args.get("range")
    if bool(items) == bool(rng):
        raise bad("Give exactly one of items or range.")
    now = now_of(ctx)
    today = today_of(ctx, now)
    target_day = parse_day(args["day"], today) if to == "day" else None
    if to == "day" and not args.get("day"):
        raise bad("to='day' needs day.")
    range_day = parse_day(rng.get("day"), today) if rng else None
    plans = prime(ctx, *days_for_refs(ctx, items or [], today), *[d for d in (target_day, range_day) if d])
    fx = Facts(ctx)
    index = NoteIndex(ctx)
    db = ctx.scheduler.state_db
    notes: List[str] = []
    not_done: List[Dict[str, Any]] = []
    confirmed = bool(args.get("confirmed"))

    # --- what is taken ---
    taken: List[Tuple[EventSpan, DayPlan]] = []
    line_only: List[LineInfo] = []
    pool_only: List[Dict[str, Any]] = []
    trims: List[Tuple[EventSpan, DayPlan, datetime, datetime]] = []
    pool = OpenPool(db)
    if items:
        for ref in items:
            prefix, raw = strip_prefix(str(ref))
            try:
                sp, pl = find_span(ctx, ref, plans)
            except VerbError as e:
                if prefix == "l" and index.line(raw) is not None and e.code == ERR_UNKNOWN_ID:
                    line_only.append(index.line(raw))
                    continue
                if prefix == "" and to in ("set_aside", "dropped", "day", "if_time") and e.code == ERR_UNKNOWN_ID:
                    rec = pool.all().get(raw.strip().lower())
                    if rec is not None:
                        pool_only.append(rec)
                        continue
                raise
            if is_calendar(sp):
                raise VerbError(ERR_UNSUPPORTED, f"{sp.title} is a calendar event; use calendar(op=decline|hide_today).")
            if is_envelope(sp):
                raise bad(f"{sp.title} is Work/Sleep; use take_off with a range and include_work/include_sleep.")
            if sp.id not in {t[0].id for t in taken}:
                taken.append((sp, pl))
    else:
        plan = plans[range_day]
        lo = time_on(rng["start"], plan, now)
        hi = end_on(rng["end"], plan, lo, now)
        if hi <= lo:
            raise bad("range end must be after start.")
        trim = rng.get("trim", True)
        for sp in sorted(plan.spans, key=lambda s: s.start_dt):
            if sp.shown_only or is_calendar(sp) or sp.start_dt >= hi or sp.end_dt <= lo:
                continue
            if sp.category == SpanCategory.WORK and not rng.get("include_work"):
                continue
            if sp.category == SpanCategory.SLEEP and not rng.get("include_sleep"):
                continue
            if sp.status in (SpanStatus.DONE, SpanStatus.PARTIAL, SpanStatus.SKIPPED):
                notes.append(f"{sp.title} is marked {sp.status.value}; left alone.")
                continue
            if lo <= sp.start_dt and sp.end_dt <= hi:
                taken.append((sp, plan))
            elif trim:
                trims.append((sp, plan, lo, hi))
            else:
                notes.append(f"{sp.title} sticks out of the range and trim is off; left alone.")

    # --- confirmation for removing user-written lines (archive) ---
    if to == "archived":
        guard: List[Dict[str, Any]] = []
        for sp, _ in taken:
            home = index.line(sp.task_id) if sp.task_id else None
            if home is not None and index.origin(home) == "user" and not confirmed:
                guard.append({"id": home.ref, "note": home.note_title, "text": home.text, "origin": "user"})
        for info in line_only:
            if index.origin(info) == "user" and not confirmed:
                guard.append({"id": info.ref, "note": info.note_title, "text": info.text, "origin": "user"})
        if guard:
            raise VerbError(ERR_NEEDS_CONFIRMATION,
                            "User-authored line requires confirmation before removal; ask and retry with confirmed=true.",
                            needs_confirmation={"why": "removing a line the user wrote", "lines": guard})

    ahead = AheadLists(db)
    set_aside_window: Optional[Dict[str, str]] = None
    set_aside_why = str(args.get("why") or "").strip()
    if to == "set_aside":
        week_start = getattr(gen_of(ctx), "week_start", "mon")
        if args.get("when"):
            try:
                set_aside_window = resolve_when(str(args["when"]), today, week_start)
            except ValueError as e:
                raise bad(str(e))
        else:
            set_aside_window = default_when(WEEK, "", today, week_start)

    def file_line(title: str, home: Optional[LineInfo], span: Optional[EventSpan], *, on_today: bool = False) -> None:
        """Where the line goes per `to`."""
        home_task = _home_task(home)
        if to == "if_time":
            note = index.role_note("today")
            if note is None:
                notes.append("No Today note: nothing was put under If there's time.")
                return
            if span is not None and on_today:
                today_remove_copy(ctx, span, index, notes)
            stage_if_time(ctx, index, title, today, because="named")
        elif to == "day":
            ahead.add(target_day, title, home_task)
        elif to == "set_aside":
            win = set_aside_window or default_when(WEEK, "", today)
            hor = SOMEDAY if win.get("when") == "someday" else (TODAY if win.get("when") == "today" else WEEK)
            entry: Dict[str, Any] = {
                "title": title,
                "task_id": home.id if home else (span.task_id if span else "") or "",
                "horizon": hor,
                "when": win["when"],
                "start": win["start"],
                "end": win["end"],
                "unknown": False,
                "pending_drop": False,
            }
            if set_aside_why:
                entry["why"] = set_aside_why
            pool.add([entry], since=today)
            pool.set(title, settled=False, unknown=False, pending_drop=False, horizon=hor,
                     when=win["when"], start=win["start"], end=win["end"],
                     **({"why": set_aside_why} if set_aside_why else {}))
        elif to == "dropped":
            pool.add([{"title": title, "task_id": home.id if home else (span.task_id if span else "") or "",
                       "horizon": DROPPED}], since=today)
            pool.set(title, horizon=DROPPED, settled=True, unknown=False, pending_drop=False,
                     dropped_on=today.isoformat(), dropped_by="assistant")
        elif to == "archived":
            _archive_line(ctx, index, title, home, today, notes)

    for sp, pl in taken:
        home = index.line(sp.task_id) if sp.task_id else None
        title = sp.title
        on_today = (pl.target_date == today)
        if pl.target_date >= today or to == "remove":
            _delete(ctx, sp, pl)
            tag(f"p:{sp.id}", "named")
        if to != "if_time":  # the Today copy goes with the plan item (if_time moves it under the heading)
            if on_today:
                today_remove_copy(ctx, sp, index, notes)
        if to != "remove":
            file_line(title, home, sp, on_today=on_today)
        if sp.status == SpanStatus.PLANNED and sp.end_dt <= now and pl.target_date <= today:
            notes.append(f"{title} was still unmarked.")
    for info in line_only:
        if to == "remove":
            notes.append(f"{info.text} is not on a plan; nothing to remove.")
            continue
        file_line(info.text, info, None)
    for rec in pool_only:
        home = index.line(rec.get("task_id") or "") if rec.get("task_id") else None
        file_line(rec["title"], home, None)
        if to in ("day", "if_time"):
            from thirties_core.carry import clear_from_open_pool
            clear_from_open_pool(db, titles=[rec["title"]], task_id=rec.get("task_id") or "")
    for sp, pl, lo, hi in trims:
        _carve(ctx, sp, pl, lo, hi)
        notes.append(f"Trimmed {sp.title} to the edges of the range.")
    return {"notes": notes, "extra_conflicts": [], "not_done": not_done}


def _carve(ctx: VerbContext, span: EventSpan, plan: DayPlan, lo: datetime, hi: datetime) -> None:
    """Cut [lo, hi) out of a span: trim an edge, or split around the middle."""
    if span.start_dt < lo and hi < span.end_dt:
        tail = EventSpan(new_span_id(), span.title, hi, span.end_dt, span.category, source=span.source,
                         task_id=span.task_id, status=span.status)
        span.end_dt = lo
        plan.spans.append(tail)
        _persist(ctx, span)
        _persist(ctx, tail)
        return
    if span.start_dt < lo:
        span.end_dt = lo
    else:
        span.start_dt = hi
    _persist(ctx, span)


def _archive_line(ctx: VerbContext, index: NoteIndex, title: str, home: Optional[LineInfo], today: date,
                  notes: List[str]) -> None:
    """File the item's home line in the month's Dropped note."""
    from thirties_core.done_log import file_dropped_op

    if not joplin_allowed():
        notes.append("Joplin writeback disabled in Preferences; filing skipped.")
        return
    note = index.notes.get(home.note_id) if home is not None else index.role_note("today")
    text = home.text if home is not None else title
    if note is None:
        notes.append("No list holds that line; nothing to file.")
        return
    nid = str(note["id"])
    _, body = note_body(ctx, nid)
    from thirties_core.joplin_writeback import remove_item

    if remove_item(body, text, 0, "any") is None:
        notes.append("The line is not on its list any more; nothing was filed.")
        return
    stage_op(ctx, file_dropped_op(nid, text, str(note.get("title") or ""), today, 0, ""), because="named")


# ----------------------------------------------------------------------------
# replan
# ----------------------------------------------------------------------------

def v_replan(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    mode = args["mode"]
    now = now_of(ctx)
    today = today_of(ctx, now)
    day = parse_day(args.get("day"), today)
    plans = prime(ctx, day, day + timedelta(days=1))
    plan = plans[day]
    fx = Facts(ctx)
    index = NoteIndex(ctx)
    notes: List[str] = []
    live_day = day == today and plan.holds(now)
    lo = (time_on(args["from"], plan, now) if args.get("from")
          else (max(thirty_ceil(now), plan.begins) if live_day else plan.begins))
    hi = end_on(args["until"], plan, lo, now) if args.get("until") else ops.sleep_start_of(plan)
    if hi <= lo:
        raise bad("until must be after from.")
    keep = {strip_prefix(k)[1] for k in (args.get("keep") or [])}
    include = {strip_prefix(k)[1] for k in (args.get("include") or [])}
    priority = [strip_prefix(k)[1] for k in (args.get("priority") or [])]
    unplaced_mode = args.get("unplaced") or "report"

    def past_unmarked(s: EventSpan) -> bool:
        return live_day and s.status == SpanStatus.PLANNED and s.end_dt <= now

    in_range = [s for s in plan.spans if not s.shown_only and s.start_dt >= lo and s.start_dt < hi]
    movable: List[EventSpan] = []
    for s in sorted(in_range, key=lambda x: x.start_dt):
        if s.id in keep or s.status != SpanStatus.PLANNED or s.category not in PLANNABLE or is_calendar(s):
            continue
        if s.id in include:
            movable.append(s)
            continue
        if past_unmarked(s):
            continue
        if fx.mark(s) in ("flexible", "tied"):
            movable.append(s)
    # items listed in include that start before the range (e.g. unmarked earlier items) are movable too
    for rid in include:
        sp = next((s for s in plan.spans if s.id == rid), None)
        if sp is not None and sp not in movable and not is_envelope(sp) and not is_calendar(sp) \
                and sp.status == SpanStatus.PLANNED:
            movable.append(sp)
    # include_past: every unmarked item whose time is over (started ones are under way, not unmarked)
    if args.get("include_past"):
        for sp in sorted(plan.spans, key=lambda x: x.start_dt):
            if (sp not in movable and sp.id not in keep and not sp.shown_only and sp.status == SpanStatus.PLANNED
                    and sp.category in PLANNABLE and not is_calendar(sp) and not is_envelope(sp)
                    and sp.end_dt <= now and sp.actual_start is None):
                movable.append(sp)
    movable_ids = {s.id for s in movable}
    unplaced: List[EventSpan] = []
    moved_ids: List[str] = []

    if mode == "fill":
        return _replan_fill(ctx, plan, day, today, fx, index, lo, hi, args, undo_id, notes)

    obstacles = [s for s in plan.spans if s.id not in movable_ids and not s.shown_only
                 and s.status != SpanStatus.SKIPPED and not (s.category == SpanCategory.WORK)]
    if mode == "shift":
        by = int(args.get("by") or 0)
        if by == 0:
            raise bad("mode='shift' needs a non-zero by (minutes).")
        delta = timedelta(minutes=by)
        order = sorted(movable, key=lambda s: s.start_dt, reverse=by > 0)
        final: Dict[str, Tuple[datetime, datetime]] = {s.id: (s.start_dt, s.end_dt) for s in movable}
        for s in order:
            ns, ne_ = s.start_dt + delta, s.end_dt + delta
            clash = ne_ > hi if by > 0 else ns < lo
            clash = clash or any(o.start_dt < ne_ and o.end_dt > ns for o in obstacles)
            clash = clash or any(oid != s.id and fs < ne_ and fe > ns for oid, (fs, fe) in final.items())
            if clash:
                unplaced.append(s)
                continue
            final[s.id] = (ns, ne_)
            s.start_dt, s.end_dt = ns, ne_
            moved_ids.append(s.id)
    else:  # relayout
        unplaced = _relayout(ctx, plan, fx, movable, obstacles, priority, lo, hi, moved_ids)
    for sid in moved_ids:
        sp = next(s for s in plan.spans if s.id == sid)
        tag(f"p:{sp.id}", "replan_range")
        _persist(ctx, sp)
    plan.spans.sort(key=lambda s: s.start_dt)
    notes.extend(crossing_notes(index, [s for s in plan.spans if s.id in moved_ids]))

    extra: List[Dict[str, Any]] = []
    for s in unplaced:
        if unplaced_mode == "report":
            extra.append({"ids": [f"p:{s.id}"], "at": f"{fmt_hhmm(s.start_dt)}–{fmt_hhmm(s.end_dt)}",
                          "titles": [s.title], "why": "didn't fit"})
        elif unplaced_mode == "tomorrow":
            _park(ctx, s, plan, index, day, today, "tomorrow", notes)
        else:
            _park(ctx, s, plan, index, day, today, "if_time", notes)
    return {"notes": notes, "extra_conflicts": extra, "not_done": []}


def _park(ctx: VerbContext, span: EventSpan, plan: DayPlan, index: NoteIndex, day: date, today: date, where: str,
          notes: List[str]) -> None:
    """An item that did not fit leaves the day's plan for tomorrow's list, or for 'If there's time'."""
    from thirties_core.day_lists import AheadLists

    home = index.line(span.task_id) if span.task_id else None
    on_today = day == today
    tag(f"p:{span.id}", "replan_range")
    _delete(ctx, span, plan)
    if where == "tomorrow":
        if on_today:
            today_remove_copy(ctx, span, index, notes)
        AheadLists(ctx.scheduler.state_db).add(day + timedelta(days=1), span.title, _home_task(home))
        return
    note = index.role_note("today") if on_today else None
    if note is None:
        AheadLists(ctx.scheduler.state_db).add(day + timedelta(days=1), span.title, _home_task(home))
        notes.append(f"{span.title}: no Today note for 'If there's time'; it waits on tomorrow's list.")
        return
    today_remove_copy(ctx, span, index, notes)
    stage_if_time(ctx, index, span.title, today, because="replan_range")


def _relayout(ctx: VerbContext, plan: DayPlan, fx: Facts, movable: List[EventSpan], obstacles: List[EventSpan],
              priority: List[str], lo: datetime, hi: datetime, moved_ids: List[str]) -> List[EventSpan]:
    """Lay the movable items out again inside [lo, hi): priority first, then stored fact order, then current order."""
    from thirties_core.item_facts import fact_order

    facts = fx.layout_facts(plan.spans, plan.reaches_from)
    by_id = {s.id: s for s in movable}
    first = [by_id[p] for p in priority if p in by_id]
    rest = [s for s in sorted(movable, key=lambda s: s.start_dt) if s.id not in {f.id for f in first}]
    ordered = first + fact_order(rest, facts) if rest else first
    ends: Dict[str, datetime] = {s.id: s.end_dt for s in plan.spans if s.id not in by_id}
    placed: Dict[str, Tuple[datetime, datetime]] = {}
    unplaced: List[EventSpan] = []
    sleeps = [s for s in plan.spans if s.category == SpanCategory.SLEEP and s.start_dt > plan.day_start]
    cursor = lo
    for span in ordered:
        length = span.end_dt - span.start_dt
        f = facts[span.id]
        earliest = max([cursor] + ([span.start_dt] if span.start_dt >= lo else [])
                       + ([f.not_before] if f.not_before else []) + [ends[a] for a in f.after if a in ends])
        if f.daylight:
            earliest = max(earliest, plan.sunrise)
        t = earliest
        for _ in range(500):
            end = t + length
            hit = [o for o in obstacles if o.start_dt < end and t < o.end_dt and not (o.category == SpanCategory.WORK)]
            hit_ends = [o.end_dt for o in hit]
            for sid, (ps, pe) in placed.items():
                if ps < end and t < pe:
                    hit_ends.append(pe)
            if not hit_ends:
                break
            t = max(hit_ends)
        end = t + length
        fits = (end <= hi and end <= plan.day_end and not (f.daylight and end > plan.sunset)
                and not any(sl.start_dt < end and t < sl.end_dt for sl in sleeps))
        if not fits:
            unplaced.append(span)
            ends[span.id] = span.end_dt
            continue
        placed[span.id] = (t, end)
        ends[span.id] = end
        cursor = end
    for span in ordered:
        if span.id in placed:
            ns, ne_ = placed[span.id]
            if (ns, ne_) != (span.start_dt, span.end_dt):
                span.start_dt, span.end_dt = ns, ne_
                moved_ids.append(span.id)
    return unplaced


def _replan_fill(ctx: VerbContext, plan: DayPlan, day: date, today: date, fx: Facts, index: NoteIndex,
                 lo: datetime, hi: datetime, args: Dict[str, Any], undo_id: str, notes: List[str]) -> Dict[str, Any]:
    from thirties_core.day_lists import AheadLists

    adds = list(args.get("add") or [])
    if not adds:
        raise bad("mode='fill' needs add (items to put into free time).")
    unplaced_mode = args.get("unplaced") or "report"
    not_done: List[Dict[str, Any]] = []
    placed: List[EventSpan] = []
    for item in adds:
        home: Optional[LineInfo] = None
        if item.get("line"):
            home = resolve_line(index, item["line"])
            title, task_id = home.text, home.id
            if any(s.task_id == home.id and not s.shown_only and s.status != SpanStatus.SKIPPED for s in plan.spans):
                not_done.append({"id": home.ref, "why": "already planned on that day"})
                continue
        else:
            title, task_id = (item.get("title") or "").strip(), None
            if not title:
                raise bad("Each add needs a title or a line.")
        minutes = item.get("minutes") or _line_length(ctx, home, fx, title) or DEFAULT_MINUTES
        length = timedelta(minutes=parse_minutes(minutes))
        i_lo = max(lo, time_on(item["after"], plan)) if item.get("after") else lo
        i_hi = min(hi, end_on(item["before"], plan, i_lo)) if item.get("before") else hi
        start = first_fit(plan, length, i_lo, i_hi, daylight=bool(item.get("daylight")))
        if start is None:
            if unplaced_mode == "tomorrow":
                AheadLists(ctx.scheduler.state_db).add(day + timedelta(days=1), title, _home_task(home))
                notes.append(f"{title} didn't fit; it waits on tomorrow's list.")
            elif unplaced_mode == "if_time" and day == today and index.role_note("today") is not None:
                stage_if_time(ctx, index, title, today, because="named")
                notes.append(f"{title} didn't fit; it is under If there's time.")
            else:
                not_done.append({"id": home.ref if home else title, "why": "didn't fit"})
            continue
        span = EventSpan(new_span_id(), title, start, start + length,
                         SpanCategory.TASK if home else SpanCategory.ACTIVITY, source="user", task_id=task_id)
        plan.spans.append(span)
        plan.spans.sort(key=lambda s: s.start_dt)
        _persist(ctx, span)
        placed.append(span)
        if day == today:
            today_add_copy(ctx, span, index, undo_id, notes, home=home)
    notes.extend(crossing_notes(index, placed))
    return {"notes": notes, "extra_conflicts": [], "not_done": not_done}
