"""The smaller verbs: period, routine, time_off, remind, quiet, memory, calendar, settings.

Every one of them does exactly what its arguments say and nothing else:

- No word or pattern gate reads the user's message, and no thread is started here.
- A verb that *stores* something (a routine's repeat, an away period, a mute) stores it and moves nothing on the plan.
  Where a verb is meant to change the plan (`routine place`, `routine skip`, `time_off off`), only those items change.
- Anything the old tools did on their own besides what was asked (learning a usual placement, placing a reminder on the
  plan, unpinning other periods, re-placing routines after an away period, skipping spans) is gone: those are separate,
  explicit arguments or separate calls.

Handlers are `v_<verb>(args, ctx, *, undo_id, dry_run)`. Reads (`period` with op `show` or `candidates`) return
`{"data": {...}}`, and so does `routine` with op `list`; writes
return `{"notes": [...], "extra_conflicts": [...], "not_done": [...]}`. The report's
`changed` list is built by the scope from what was actually written.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from thirties_core.models import EventSpan, SpanCategory, SpanStatus, new_span_id
from thirties_core.verbs import ops
from thirties_core.verbs.envelope import (
    ERR_BAD_ARGS,
    ERR_UNKNOWN_ID,
    ERR_UNSUPPORTED,
    VerbContext,
    VerbError,
    fmt_hhmm,
    parse_day,
    parse_minutes,
    parse_time,
    strip_prefix,
    time_on,
)
from thirties_core.verbs.lists import _Run as _ListsRun
from thirties_core.verbs.scope import active_scope

logger = logging.getLogger(__name__)

PROFILE_SECTION_NAMES = {
    "habits": "Habits & routines",
    "near_goals": "Near-term goals",
    "long_goals": "Long-term goals",
    "preferences": "Preferences",
}
RULES_SECTION = "Approved rules"
LEARNED_SECTION = "What I've learned"
MAX_LEARNED_LINES = 15
_RULE_LINE_RE = re.compile(r"^\s*-\s*R(\d+):")
_STEP_AT_RE = re.compile(r"^(wake(\+\d+)?|\d{1,2}:\d{2})$")


# --- shared helpers ------------------------------------------------------------------------------------------------

def _bad(message: str) -> VerbError:
    return VerbError(ERR_BAD_ARGS, message)


def _need(args: Dict[str, Any], name: str, what: str) -> Any:
    value = args.get(name)
    if value in (None, "", []):
        raise _bad(f"{what} requires {name!r}.")
    return value


def _frozen_now(ctx: VerbContext) -> datetime:
    scope = active_scope()
    if scope is not None:
        return scope.now
    from thirties_core.astronomy import get_current_time
    return get_current_time(getattr(ctx.scheduler, "tz", None) or timezone.utc)


def _today(ctx: VerbContext) -> date:
    from thirties_core.day_edges import day_at
    return day_at(ctx.scheduler.state_db, ctx.scheduler.config.general, _frozen_now(ctx))


def _day(ctx: VerbContext, value: Any, default: str = "today") -> date:
    return parse_day(default if value in (None, "") else str(value), _today(ctx))


def _bounds(ctx: VerbContext, day: date):
    """An empty plan that only knows the day's clock (start, end, sun): nothing is stored by making it."""
    from thirties_core.astronomy import build_base_thirties, get_solar_phases
    from thirties_core.models import DayPlan
    sched = ctx.scheduler
    gen = sched.config.general
    phases = get_solar_phases(gen.latitude, gen.longitude, day, sched.tz)
    return DayPlan(target_date=day, blocks=build_base_thirties(gen.latitude, gen.longitude, day, sched.tz),
                   sunrise=phases["sunrise"], sunset=phases["sunset"])


def _stored_plan(ctx: VerbContext, day: date):
    """The day's clock plus the spans already stored for it. Unlike building the day, this writes nothing (it does
    not lay down the day's default Work/Sleep), so the report lists only what the verb itself changed."""
    plan = _bounds(ctx, day)
    from thirties_core.day_edges import canvas_start, load_spans
    gen = ctx.scheduler.config.general
    next_start = canvas_start(gen, day + timedelta(days=1))[0]
    load_spans(ctx.scheduler.state_db, plan, next_start, opens=canvas_start(gen, day)[1])
    return plan


def _now_iso(ctx: VerbContext) -> str:
    return _frozen_now(ctx).isoformat()


def _tool_error_types() -> tuple:
    types: List[type] = [ValueError]
    try:
        from thirties_core.assistant_tools import ToolError
        types.append(ToolError)
    except Exception:  # pragma: no cover - the old tools may be gone later
        pass
    try:
        from thirties_core.clock import ClockError
        types.append(ClockError)
    except Exception:  # pragma: no cover
        pass
    try:
        from thirties_core.calendar_modes import CalendarModeError
        types.append(CalendarModeError)
    except Exception:  # pragma: no cover
        pass
    return tuple(types)


def _call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Run an existing store/helper; whatever it refuses with is returned as a bad_args refusal."""
    try:
        return fn(*args, **kwargs)
    except VerbError:
        raise
    except _tool_error_types() as e:
        raise _bad(str(e)) from e


def _assistant(ctx: VerbContext, what: str) -> Any:
    a = ctx.assistant_tools
    if a is None:
        raise VerbError(ERR_UNSUPPORTED, f"{what} needs the app's assistant tools, which aren't connected here.")
    return a


def _pt(ctx: VerbContext) -> Any:
    pt = ctx.plan_tools or getattr(ctx.assistant_tools, "pt", None)
    if pt is None:
        raise VerbError(ERR_UNSUPPORTED, "Plans beyond the day aren't available here.")
    return pt


def _services_tasks(ctx: VerbContext) -> List[Any]:
    services = ctx.services or getattr(ctx.assistant_tools, "s", None)
    return list(getattr(services, "tasks", None) or [])


@contextlib.contextmanager
def _config_guard(ctx: VerbContext, dry_run: bool) -> Iterator[None]:
    """Old settings helpers also change the live config object. A dry run (or a call that fails) puts it back."""
    config = ctx.scheduler.config
    names = ("assistant", "calendar", "general")
    snapshot = {n: copy.deepcopy(getattr(config, n)) for n in names if hasattr(config, n)}
    try:
        yield
    except BaseException:
        for n, value in snapshot.items():
            setattr(config, n, value)
        raise
    if dry_run:
        for n, value in snapshot.items():
            setattr(config, n, value)


def _parse_at(value: str, plan: Any, what: str = "time") -> datetime:
    return time_on(str(value), plan)


def _parse_until(value: str, plan: Any, now: datetime) -> datetime:
    """'HH:MM' on the diurnal day, or 'YYYY-MM-DDTHH:MM'."""
    text = str(value).strip()
    if "T" in text:
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as e:
            raise VerbError(ERR_BAD_ARGS, f"Invalid until {value!r}; use HH:MM or YYYY-MM-DDTHH:MM.") from e
        return dt if dt.tzinfo else dt.replace(tzinfo=plan.day_start.tzinfo)
    at = time_on(text, plan)
    # "until 06:30" is a time still to come: this morning's once it's gone by means the next one
    return at + timedelta(days=1) if at < plan.day_start and at <= now else at


def _floor30(dt: datetime) -> str:
    return dt.replace(minute=0 if dt.minute < 30 else 30, second=0, microsecond=0).strftime("%H:%M")


def _span_ref(ctx: VerbContext, ref: Any, day: Optional[date] = None):
    """A plan item by `p:` id (or exact unique title) on `day` (default today), else by id anywhere."""
    plan, span = ops.find_span_any_day(ctx, str(ref), day or _today(ctx))
    return plan, span


# --- period ----------------------------------------------------------------------------------------------------------

def _planner(ctx: VerbContext) -> Any:
    from thirties_core.horizons import HorizonPlanner
    return HorizonPlanner(_pt(ctx), _services_tasks(ctx))


def _period_arg(planner: Any, args: Dict[str, Any]) -> Any:
    text = args.get("period") or "this week"
    return _call(planner.period, text)


def _line_task(ctx: VerbContext, planner: Any, ref: str, run: _ListsRun) -> Dict[str, str]:
    """A list line's id, wording and note, from the loaded tasks or the line-id table."""
    raw = strip_prefix(str(ref))[1]
    t = next((x for x in planner.tasks if x.id == raw), None)
    if t is not None:
        return {"id": t.id, "title": t.title, "note_id": (t.parent_note_id if t.is_checkbox_item else t.id) or "",
                "list_title": t.parent_note_title or ""}
    ln = run.line(f"l:{raw}")
    return {"id": raw, "title": ln.text, "note_id": ln.note_id, "list_title": str(ln.note.get("title") or "")}


def v_period(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    op = args["op"]
    planner = _planner(ctx)
    if op in ("show", "candidates"):
        p = _period_arg(planner, args)
        label = planner.label(p)
        if op == "show":
            items = []
            for row in planner.plan_items(p):
                row = dict(row)
                if row.get("on") is not None and hasattr(row["on"], "isoformat"):
                    row["on"] = row["on"].isoformat()
                items.append(row)
            return {"data": {"period": p.key, "label": label, "text": planner.describe_plan(p), "items": items}}
        from thirties_core.horizons import ROOM
        cands = [c.to_dict() for c in planner.candidates(p, limit=args.get("limit") or 12)]
        open_now = [r for r in planner.plan_items(p) if r.get("status") in ("open", "scheduled")]
        room = ROOM.get(p.level)
        return {"data": {"period": p.key, "label": label, "candidates": cands,
                         "pinned_open": len(open_now),
                         "room_left": None if room is None else max(0, room - len(open_now))}}

    items = args.get("items") or []
    if not items:
        raise _bad(f"period(op={op!r}) needs 'items'.")
    run = _ListsRun(args, ctx, undo_id, dry_run)
    extra: List[Dict[str, Any]] = []
    notes: List[str] = []
    if op == "pin":
        p = _period_arg(planner, args)
        today = planner.today()
        if p.end < today:
            raise _bad(f"{planner.label(p)} is over.")
        budget = args.get("budget") or {}
        sessions = budget.get("sessions")
        minutes = budget.get("minutes")
        if sessions is not None and p.level == "day":
            raise _bad("Session budgets apply to week, month, quarter, or year periods only.")
        from thirties_core.horizons import YEARS, period_of
        for ref in items:
            info = _line_task(ctx, planner, ref, run)
            if p.level == "day":
                plan, slot = period_of("week", p.start, planner.week_start), p.start.isoformat()
            elif p.level == YEARS:
                plan, slot = p, p.end.isoformat()
            elif p.level == "quarter":
                plan, slot = period_of("year", p.start, planner.week_start), p.start.isoformat()
            else:
                plan, slot = p, ""
            for r in planner.plans.rows(item_id=info["id"]):  # other pins stay; they are only reported
                if r["id"] == f"{plan.key}|{info['id']}":
                    continue
                other = planner.where_pinned(r)
                if (r["level"] == plan.level and r["period"] != plan.start.isoformat()) or not other.overlaps(p):
                    extra.append({"ids": [f"l:{info['id']}"], "at": planner.label(other), "titles": [info["title"]],
                                  "why": f"also pinned to {planner.label(other)}; it was not unpinned"})
            planner.plans.put(info["id"], info["title"], info["note_id"], info["list_title"], plan, slot)
            if sessions is not None:
                planner.plans.set_effort(f"{plan.key}|{info['id']}", int(sessions), int(minutes or 0))
        notes.append(f"Pinned {len(items)} item(s) to {planner.label(p)}.")
    else:  # unpin
        p = _call(planner.period, args["period"]) if args.get("period") else None
        for ref in items:
            info = _line_task(ctx, planner, ref, run)
            removed = planner.unpin(info["id"], p)
            if not removed:
                notes.append(f"l:{info['id']} wasn't pinned to {planner.label(p) if p else 'any period'}.")
    return {"notes": notes, "extra_conflicts": extra, "not_done": []}


# --- routine ---------------------------------------------------------------------------------------------------------

class _RoutineRun:
    def __init__(self, args: Dict[str, Any], ctx: VerbContext, undo_id: str, dry_run: bool) -> None:
        self.a = args
        self.ctx = ctx
        self.undo_id = undo_id
        self.dry_run = dry_run
        self.db = ctx.scheduler.state_db
        self.gen = ctx.scheduler.config.general
        self.notes: List[str] = []
        self.extra: List[Dict[str, Any]] = []
        self.lists = _ListsRun(args, ctx, undo_id, dry_run)

    # --- routines and their notes ---

    def routine_note(self, name: str) -> Dict[str, Any]:
        from thirties_core.routines import is_own
        notes = self.routine_notes()
        found = [n for n in notes if str(n.get("title") or "").strip().lower() == str(name).strip().lower()]
        if len([n for n in found if not is_own(n)]) == 1 or len(found) == 1:
            return found[0]  # one with steps first
        raise VerbError(ERR_UNKNOWN_ID, f"No routine called {name!r}.", candidates=self._named(notes))

    @staticmethod
    def _named(notes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        from thirties_core.routines import is_own
        return [{**({} if is_own(n) else {"id": f"n:{n['id']}"}), "title": n.get("title", "")} for n in notes[:10]]

    def routine_notes(self) -> List[Dict[str, Any]]:
        """Every routine: the notes of the ones with steps, then the ones without, each as a note with no lines."""
        from thirties_core.routines import note_of
        roles = self.lists.roles()
        return ([n for n in self.lists._all_notes() if (roles.get(str(n.get("id"))) or {}).get("role") == "routine"]
                + [note_of(r) for r in self.book().own()])

    def place_note(self) -> Dict[str, Any]:
        """The routine `place` names; with no name, the only one with steps (more than one needs a name)."""
        from thirties_core.routines import is_own
        name = str(self.a.get("name") or "").strip()
        if name:
            return self.routine_note(name)
        notes = self.routine_notes()
        with_steps = [n for n in notes if not is_own(n)]
        if len(with_steps) == 1:
            return with_steps[0]
        raise VerbError(ERR_BAD_ARGS, "routine(op='place') needs 'name'.",
                        candidates=self._named(notes))

    @staticmethod
    def steps(note: Dict[str, Any]) -> List[str]:
        from thirties_core.routines import RoutineTools
        return RoutineTools.steps(note)

    @staticmethod
    def raw_steps(note: Dict[str, Any]) -> List[str]:
        from thirties_core.routines import RoutineTools
        return RoutineTools.raw_steps(note)

    def book(self):
        from thirties_core.routines import RoutineBook
        return RoutineBook(self.db)

    def normalize_parts(self, note: Dict[str, Any], parts: List[Dict[str, Any]], plan: Any) -> List[Dict[str, Any]]:
        from thirties_core.routines import follow, part_of
        from thirties_core.step_times import clean_title, key as step_key
        by_text = {s.lower(): s for s in self.steps(note)}
        out: List[Dict[str, Any]] = []
        for part in parts:
            names = part.get("steps") or part.get("items") or list(by_text.values())
            items = [by_text.get(step_key(str(n)), clean_title(str(n))) for n in names if str(n).strip()]
            start, after = str(part.get("start") or "").strip(), str(part.get("after") or "").strip()
            if not items or not (start or after):
                raise _bad("Each part needs 'start' (HH:MM) or 'after', and its steps.")
            if start.startswith("wake") and _STEP_AT_RE.match(start):
                at = start
            else:
                at = _floor30(_parse_at(start, plan)) if start else ""
            if after:
                after, at = _call(follow, self.book(), plan, after, at)
            out.append(part_of(items, at, str(part.get("fallback") or ""), after))
        return out

    # --- set ---

    def op_set(self) -> None:
        from thirties_core.routines import note_of, own_routine, parse_repeat
        a = self.a
        name = str(_need(a, "name", "routine(op='set')")).strip()
        repeat = _call(parse_repeat, a["repeat"], self.gen) if a.get("repeat") else None
        try:
            note = self.routine_note(name)
        except VerbError:
            if not (repeat or a.get("at") or a.get("after")):  # nothing says how it goes: not a new one
                raise
            note = note_of(own_routine(name))
            others = [n["title"] for n in self.routine_notes()]
            self.notes.append(f"{name} is a new routine, without steps."
                              + (f" The others: {', '.join(others)}." if others else ""))
        self._set(note, repeat)

    def _set(self, note: Dict[str, Any], repeat: Optional[Dict[str, Any]]) -> None:
        from thirties_core.routines import describe_repeat, time_text
        from thirties_core.step_times import key as step_key
        a = self.a
        book = self.book()
        r = book.get(str(note["id"]), str(note.get("title") or ""))
        today = _today(self.ctx)
        plan = _bounds(self.ctx, today)
        said = []
        if r.own:
            r.removed = False
            r.repeat = r.repeat or {"every": "day"}
        if repeat:
            r.repeat = repeat
            said.append(f"it repeats {describe_repeat(r.repeat)}")
        if a.get("last_done") not in (None, ""):
            r.last_done = _day(self.ctx, a["last_done"]).isoformat()
            said.append(f"last done {r.last_done}")
        if a.get("parts"):
            new = self.normalize_parts(note, a["parts"], plan)
            if r.own and (len(new) > 1 or {step_key(i) for i in new[0]["items"]} != {step_key(r.title)}):
                raise _bad(f"{r.title} has no steps. One with steps needs a note with them, given the routine role.")
            r.parts, r.placement_source = new, "user"
            said.append("its usual placement")
        elif a.get("at") or a.get("after"):
            r.parts, r.placement_source = [self._timed_part(note, r, plan)], "user"
            said.append(f"its usual time, {time_text(r.parts[0])}")
        elif a.get("confirm"):
            r.parts, r.placement_source = self._from_plan(note, r, _stored_plan(self.ctx, today)), "user"
            if not r.parts:
                raise _bad(f"{note['title']} isn't on {today.isoformat()}'s plan, so there's no placement to keep. "
                           "Give parts.")
            said.append("today's placement as the usual one")
        if a.get("minutes"):
            if not r.own:
                raise _bad(f"{r.title} has steps: each part of it is one half hour.")
            r.minutes = parse_minutes(a["minutes"])
            said.append(f"it takes {r.minutes} min")
        if a.get("fixed") is not None:
            r.fixed = bool(a["fixed"])
            said.append("its time is fixed" if r.fixed else "its time can move")
        if a.get("fallback") not in (None, ""):
            fb = a["fallback"] if isinstance(a["fallback"], list) else [a["fallback"]]
            if not r.parts:
                raise _bad(f"{note['title']} has no usual placement yet; give parts first.")
            for k, p in enumerate(r.parts):
                p["fallback"] = str(fb[k] if k < len(fb) else fb[-1]).strip()
            said.append("where a missed part goes")
        if not said:
            raise _bad("Say what to record: repeat, at, after, minutes, fixed, last_done, parts, confirm or fallback.")
        book.save(r)
        self.notes.append(f"Stored for {note['title']}: " + ", ".join(said) + ". Nothing on the plan changed."
                          + ("" if r.parts or r.schedule.get("every") == "asked" else " It has no usual time yet."))

    def _timed_part(self, note: Dict[str, Any], r: Any, plan: Any) -> Dict[str, Any]:
        """The one part of a routine whose usual time is given by itself ('at', 'after')."""
        from thirties_core.routines import follow, part_of
        from thirties_core.step_times import key as step_key
        if len(r.parts) > 1:
            raise _bad(f"{r.title} has {len(r.parts)} parts: give parts, each with its start.")
        old = r.parts[0] if r.parts else part_of(self.steps(note), "")
        at, after = str(self.a.get("at") or "").strip(), str(self.a.get("after") or "").strip()
        if at and not (at.startswith("wake") and _STEP_AT_RE.match(at)):
            start = _parse_at(at, plan)
            at = start.strftime("%H:%M") if r.own else _floor30(start)
        if after:
            if step_key(after) == step_key(r.title):
                raise _bad(f"{r.title} can't come after itself.")
            after, at = _call(follow, self.book(), plan, after, at)
        return part_of(old["items"], at, old.get("fallback", ""), after)

    def _from_plan(self, note: Dict[str, Any], r: Any, plan: Any) -> List[Dict[str, Any]]:
        from thirties_core.step_times import key as step_key
        names = {s.lower(): s for s in self.steps(note)}
        names.update({i.lower(): i for p in r.parts for i in p["items"]})
        groups: Dict[str, List[str]] = {}
        for span in sorted(plan.spans, key=lambda s: s.start_dt):
            name = names.get(step_key(span.title))
            if name and span.status != SpanStatus.SKIPPED and not span.is_envelope:
                groups.setdefault(span.start_dt.replace(minute=0 if span.start_dt.minute < 30 else 30)
                                  .strftime("%H:%M"), []).append(name)
        old = {p["at"]: p.get("fallback", "") for p in r.parts}
        return [{"items": items, "at": at, "fallback": old.get(at, "")} for at, items in sorted(groups.items())]

    # --- skip ---

    def op_skip(self) -> None:
        from thirties_core.routines import last_done_on, next_due
        from thirties_core.step_times import key as step_key
        a = self.a
        note = self.routine_note(a["name"])
        day = _day(self.ctx, a.get("day"))
        how = a.get("skip") or "today"
        book = self.book()
        r = book.get(str(note["id"]), str(note.get("title") or ""))
        if how == "today":
            r.snoozed_until = (day + timedelta(days=1)).isoformat()
        elif how == "this_time":
            r.skipped_on = day.isoformat()
        else:
            if a.get("until") in (None, ""):
                raise _bad("routine(op='skip', skip='until') needs 'until'.")
            back = _day(self.ctx, a["until"])
            if back <= day:
                raise _bad(f"{back.isoformat()} isn't after {day.isoformat()}.")
            r.snoozed_until = back.isoformat()
        book.save(r)
        names = {s.lower() for s in self.steps(note)} | {i.lower() for p in r.parts for i in p["items"]}
        plan = _stored_plan(self.ctx, day)
        steps = [s for s in plan.spans if s.status == SpanStatus.PLANNED and not s.is_envelope
                 and s.source != "calendar" and step_key(s.title) in names]
        now_iso = _now_iso(self.ctx)
        for s in steps:
            s.status = SpanStatus.SKIPPED
            self.db.upsert_span(s, updated_at=now_iso)
        if day == _today(self.ctx):
            self._drop_today_group(str(note.get("title") or ""))
        self.notes.append(f"Marked {len(steps)} planned step(s) of {note['title']} skipped on {day.isoformat()}.")
        upcoming = None
        try:
            upcoming = next_due(r, day, self.gen, last_done_on(self.db, note, r, self.gen))
        except Exception:
            upcoming = None
        if upcoming:
            self.notes.append(f"Next due {upcoming.isoformat()}.")

    def _drop_today_group(self, title: str) -> None:
        today = self.lists.today_id()
        writer = self.ctx.writer_factory() if self.ctx.writer_factory else None
        if not today or writer is None or not getattr(writer, "allowed", False):
            return
        scope = active_scope()
        if scope is not None:
            scope.tag_reason(f"n:{today}", "today_copy")
        writer.submit({"op": "remove", "note_id": today, "title": title.strip()})

    # --- place ---

    def op_place(self) -> None:
        from thirties_core import step_times
        from thirties_core.item_ids import line_id, line_ids
        from thirties_core.routines import RoutineTools, is_own
        a = self.a
        note = self.place_note()
        if is_own(note):
            self._place_own(note)
            return
        day = _day(self.ctx, a.get("day"))
        plan = _stored_plan(self.ctx, day)
        parts_in = a.get("parts")
        if not parts_in:
            raise _bad("routine(op='place') needs 'parts': [{start, steps}].")
        overlap = a.get("overlap") or "leave"
        raw_steps = self.raw_steps(note)
        by_key = {step_times.key(s): s for s in reversed(raw_steps)}
        parts = [{"start": p.get("start"), "items": list(p.get("steps") or p.get("items") or self.steps(note))}
                 for p in parts_in]
        for p in parts:
            if not p["start"]:
                raise _bad("Each part needs 'start' (HH:MM).")
        parts = self._widen(note, plan, parts)
        named = {step_times.key(str(i)) for p in parts for i in p["items"]}
        now_iso = _now_iso(self.ctx)
        # placing it again moves it: this routine's steps named here come off where they're still to do
        ids = {i for s in raw_steps if step_times.key(s) in named for i in line_ids(self.db, str(note["id"]), s)}
        done = {step_times.key(s.title) for s in plan.spans if s.status == SpanStatus.DONE}
        moving = [s for s in plan.spans if s.status == SpanStatus.PLANNED and not s.is_envelope
                  and s.source != "calendar" and step_times.key(s.title) in named
                  and step_times.key(s.title) not in done and (not s.task_id or s.task_id in ids)]
        gone = {s.id for s in moving}
        for s in moving:
            self.db.delete_span(s.id, updated_at=now_iso)
        plan.spans = [s for s in plan.spans if s.id not in gone]
        on_plan = {step_times.key(s.title) for s in plan.spans if s.status in (SpanStatus.PLANNED, SpanStatus.DONE)}
        placed: List[EventSpan] = []
        at_own_time = set()  # steps whose line starts with a time the user wrote
        for part in parts:
            todo = [by_key.get(step_times.key(str(n)), str(n).strip()) for n in part["items"]]
            todo = [t for t in todo if step_times.key(t) not in on_plan]
            if not todo:
                continue
            if len(todo) > 30:
                raise _bad("A part holds at most 30 steps (it takes one half hour).")
            first = _parse_at(part["start"], plan)
            from thirties_core.day_edges import early_note
            early = early_note(plan, first, _frozen_now(self.ctx) if day == _today(self.ctx) else None)
            if early:
                self.notes.append(early)
            for k, text in enumerate(todo):
                own = step_times.step_start(text, first)
                if own is not None and plan.reaches_from <= own < plan.day_end:
                    begin, finish = own, own + timedelta(minutes=max(1, 30 // len(todo)))
                else:
                    begin = first + timedelta(minutes=30 * k // len(todo))
                    finish = first + timedelta(minutes=30 * (k + 1) // len(todo))
                    if finish <= begin:
                        finish = begin + timedelta(minutes=1)
                in_note = step_times.key(text) in by_key
                sp = EventSpan(new_span_id(), step_times.clean_title(text), begin, finish,
                               SpanCategory.TASK if in_note else SpanCategory.ACTIVITY,
                               task_id=line_id(self.db, str(note["id"]), text) if in_note else None)
                self.db.upsert_span(sp, updated_at=now_iso)
                plan.spans.append(sp)
                placed.append(sp)
                if own is not None and begin == own:
                    at_own_time.add(sp.id)
        plan.spans.sort(key=lambda s: s.start_dt)
        if not placed:
            self.notes.append(f"{note['title']} is already on the plan; nothing was placed.")
        fixed = self.book().get(str(note["id"])).fixed
        for sp in placed:
            if fixed:
                self._fix(sp)
            self._overlap(plan, sp, overlap)
        from thirties_core import half_hours
        self.notes.extend(half_hours.notes([s for s in placed if s.id not in at_own_time], lambda s: True))
        if placed and day == _today(self.ctx):
            self._today_group(note, placed)
        try:
            from thirties_core import routine_parts
            routine_parts.record(self.db, day, str(note["id"]),
                                 [{"items": p["items"]} for p in parts])
        except Exception as e:
            logger.debug("routine_parts.record skipped: %s", e)
        if a.get("learn"):
            book = self.book()
            r = book.get(str(note["id"]), str(note.get("title") or ""))
            if r.placement_source == "user" or (r.fixed and r.parts):
                self.notes.append("User-confirmed usual placement kept unchanged.")
            else:
                new = self.normalize_parts(note, [{"start": p["start"], "steps": p["items"]} for p in parts], plan)
                r.parts, r.placement_source = RoutineTools._merge_parts(r.parts, new), "learned"
                book.save(r)
                self.notes.append("Stored placement as default.")
        if moving:
            self.notes.append(f"Moved {len(moving)} step(s) of {note['title']} that were already planned.")

    def _fix(self, sp: EventSpan) -> None:
        from thirties_core.verbs import plan as v_plan
        v_plan.set_fixed(self.ctx, sp, True, v_plan.Facts(self.ctx))

    def _place_own(self, note: Dict[str, Any]) -> None:
        """A routine without steps goes on as one item, at the time given, else at its usual one. Placing it again
        moves it."""
        from thirties_core.routines import part_of, part_start
        from thirties_core.step_times import key as step_key
        from thirties_core.verbs import plan as v_plan
        a, book = self.a, self.book()
        r = book.get(note["id"], note["title"])
        day = _day(self.ctx, a.get("day"))
        plan = _stored_plan(self.ctx, day)
        given = (a.get("parts") or [{}])[0]
        at = a.get("at") or given.get("start") or ""
        start = _parse_at(at, plan) if at else part_start(book, plan, r.parts[0]) if r.parts else None
        if start is None:
            raise _bad(f"{r.title} has no usual time yet: give 'at' (HH:MM).")
        there = [s for s in plan.spans if step_key(s.title) == step_key(r.title) and not s.is_envelope
                 and s.source != "calendar"]
        if any(s.status == SpanStatus.DONE for s in there):
            self.notes.append(f"{r.title} is already done on {day.isoformat()}; nothing was placed.")
            return
        moving = [s for s in there if s.status == SpanStatus.PLANNED]
        for s in moving:
            self.db.delete_span(s.id, updated_at=_now_iso(self.ctx))
        out = v_plan.v_place({"title": r.title, "day": day.isoformat(), "start": start.strftime("%H:%M"),
                              "minutes": a.get("minutes") or r.minutes, "fixed": r.fixed, "category": "activity",
                              "overlap": a.get("overlap") or "leave"}, self.ctx, undo_id=self.undo_id,
                             dry_run=self.dry_run)
        self.notes += out.get("notes") or []
        if moving:
            self.notes.append(f"Moved {r.title}, which was already planned.")
        if a.get("learn"):
            if r.placement_source == "user" or (r.fixed and r.parts):
                self.notes.append("User-confirmed usual placement kept unchanged.")
            else:
                r.parts, r.placement_source = [part_of([r.title], start.strftime("%H:%M"))], "learned"
                book.save(r)
                self.notes.append("Stored placement as default.")

    def _widen(self, note: Dict[str, Any], plan: Any, parts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """routine_parts.widen: naming a whole part brings the part's other steps along. Reported when it does."""
        pt = self.ctx.plan_tools or getattr(self.ctx.assistant_tools, "pt", None)
        if pt is None:
            return parts
        try:
            from thirties_core import routine_parts
            wide = routine_parts.widen(pt, note, plan, copy.deepcopy(parts), False)
        except Exception as e:
            logger.debug("routine_parts.widen skipped: %s", e)
            return parts
        if wide != parts:
            added = sorted({str(i) for p in wide for i in p.get("items", [])}
                           - {str(i) for p in parts for i in p.get("items", [])})
            self.notes.append("Its part moves whole: also placed " + ", ".join(added) + ".")
            return wide
        return parts

    def _overlap(self, plan: Any, sp: EventSpan, overlap: str) -> None:
        if overlap == "leave":
            return
        clashes = [s for s in plan.spans if s.id != sp.id and not s.shown_only and not s.is_envelope
                   and s.status not in (SpanStatus.SKIPPED, SpanStatus.DONE)
                   and s.start_dt < sp.end_dt and s.end_dt > sp.start_dt]
        if overlap == "share":
            for other in clashes:
                ops.record_day_share(self.db, plan.target_date, sp.id, other.id)
        elif overlap == "make_room":
            from thirties_core.verbs import plan as v_plan
            v_plan.make_room(self.ctx, plan, sp, v_plan.Facts(self.ctx))

    def _today_group(self, note: Dict[str, Any], placed: List[EventSpan]) -> None:
        today = self.lists.today_id()
        writer = self.ctx.writer_factory() if self.ctx.writer_factory else None
        if not today or writer is None or not getattr(writer, "allowed", False):
            return
        from thirties_core.models import TaskItem
        from thirties_core.today import TodayLinks, group_items
        from thirties_core.verbs.plan import note_body

        title = str(note.get("title") or "").strip()
        _, body = note_body(self.ctx, today)  # as this call sees it, earlier staged edits included
        have = group_items({"body": body}, title)
        have_keys = {t.strip().lower() for t in (have or [])}
        # a step already under the routine's Today line keeps that line: placing it again moves only the plan item
        missing = list(dict.fromkeys(s.title for s in placed if s.title.strip().lower() not in have_keys))
        if missing:
            scope = active_scope()
            if scope is not None:
                scope.tag_reason(f"n:{today}", "today_copy")
            if have is None:
                writer.submit({"op": "add_task", "note_id": today, "title": title})
            writer.submit({"op": "break_down", "note_id": today, "parent_title": title, "steps": missing,
                           "ticked_too": True})
        links = TodayLinks(self.db)
        for sp in placed:  # each step's Today line stands for its line in the routine note
            if sp.task_id:
                links.link(sp.title, TaskItem(id=sp.task_id, source_notebook="", title=sp.title,
                                              is_checkbox_item=True, parent_note_id=str(note["id"]),
                                              parent_note_title=title, list_role="routine"))

    # --- remove, list, and the older name for one without steps ---

    def op_remove(self) -> None:
        self._remove(self.routine_note(_need(self.a, "name", "routine(op='remove')")))

    def _remove(self, note: Dict[str, Any]) -> None:
        from thirties_core.routines import is_own
        if not is_own(note):
            raise _bad(f"{note['title']}'s steps are a note: it stops being a routine when that note's role changes "
                       "(lists).")
        book = self.book()
        r = book.get(note["id"], note["title"])
        r.removed = True
        book.save(r)
        self.notes.append(f"{r.title} is no longer a routine. Nothing on the plan changed.")

    def listed(self) -> Dict[str, Any]:
        """Every routine with its settings, for op 'list'."""
        from thirties_core.routines import (describe_repeat, is_due, is_own, last_done_on, next_due, part_start,
                                            time_text)
        book, day = self.book(), _day(self.ctx, self.a.get("day"))
        plan = _stored_plan(self.ctx, day)
        out = []
        for note in self.routine_notes():
            r = book.get(str(note["id"]), str(note.get("title") or ""))
            done = last_done_on(self.db, note, r, self.gen)
            entry: Dict[str, Any] = {"name": r.title, "repeat": describe_repeat(r.schedule), "fixed": r.fixed}
            if is_own(note):
                entry["minutes"] = r.minutes
            else:
                entry["steps"] = self.steps(note)
            times = []
            for p in r.parts:
                start = part_start(book, plan, p)
                times.append({"at": time_text(p), **({"start": fmt_hhmm(start)} if start else {}),
                              **({} if r.own else {"steps": p["items"]}),
                              **({"fallback": p["fallback"]} if p.get("fallback") else {})})
            due = is_due(r, day, self.gen, done)
            upcoming = None if due else next_due(r, day, self.gen, done)
            entry.update({"usual": times, "due": due, "last_done": done.isoformat() if done else None,
                          **({"next": upcoming.isoformat()} if upcoming else {})})
            out.append(entry)
        return {"day": day.isoformat(), "routines": out}

    def op_anchor(self) -> None:
        from thirties_core.routines import note_of, own_id, repeat_on
        spec = self.a.get("anchor") or {}
        action = spec.get("action") or "add"
        self.db.set_sync_meta("anchors_offered", "answered")
        if action == "decline":
            self.notes.append("Noted: nothing goes on every day by itself for now.")
            return
        title = str(_need(self.a, "name", "routine(op='anchor')")).strip()
        r = self.book().get(own_id(title), title)
        if action == "remove":
            if not r.updated_at or r.removed:
                raise VerbError(ERR_UNKNOWN_ID, f"There's no routine called {title!r}.")
            self._remove(note_of(r))
            return
        if not spec.get("at") and not r.parts:
            raise _bad(f"What time is {title} usually? Give anchor.at.")
        repeat = _call(repeat_on, spec["days"], self.gen) if spec.get("days") else None
        self.a = {"name": title, "at": spec.get("at"), "minutes": spec.get("minutes")}
        self._set(note_of(r), repeat)

    # --- week ---

    def op_week(self) -> None:
        from thirties_core.settings import Settings
        from thirties_core.week import DAYS, thirty_index, work_days
        week_arg = self.a.get("week")
        if not isinstance(week_arg, dict) or not week_arg:
            raise _bad("routine(op='week') needs 'week': {mon..sun: {work: 'HH:MM-HH:MM' | null, sleep: ...}}.")
        gen = self.gen
        settings = Settings(self.db)
        week = {k: dict(v) for k, v in (getattr(gen, "week", None) or {}).items()}
        workdays = [d for d in DAYS if d in work_days(gen)]
        work_said = sleep_said = False

        def span_of(text: str, what: str) -> Tuple[int, int]:
            # The schema says 24-hour HH:MM, so a bare "10:00" is ten in the morning, never ambiguous.
            m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", str(text))
            if not m:
                raise _bad(f"{what} must read 'HH:MM-HH:MM', got {text!r}.")
            h1, m1, h2, m2 = (int(g) for g in m.groups())
            if not (0 <= h1 <= 23 and 0 <= h2 <= 23 and 0 <= m1 <= 59 and 0 <= m2 <= 59):
                raise _bad(f"{what} must read 'HH:MM-HH:MM' in 24-hour time, got {text!r}.")
            a = thirty_index(time(h1, m1))
            b = thirty_index(time(h2, m2), round_up=True)
            return a, b

        for key, entry in week_arg.items():
            day = str(key).strip().lower()[:3]
            if day not in DAYS:
                raise _bad(f"{key!r} is not a weekday (mon..sun).")
            if not isinstance(entry, dict):
                raise _bad(f"{key}: give {{work, sleep}}.")
            if "work" in entry:
                work_said = True
                if entry["work"] is None:
                    workdays = [d for d in workdays if d != day]
                else:
                    start, end = span_of(entry["work"], f"{key}.work")
                    if day not in workdays:
                        workdays.append(day)
                    week.setdefault(day, {}).update({"work_start_thirty": start, "work_end_thirty": (end - 1) % 48})
            if entry.get("sleep"):
                sleep_said = True
                bed, wake = span_of(entry["sleep"], f"{key}.sleep")
                week.setdefault(day, {}).update({"sleep_start_thirty": bed, "sleep_end_thirty": wake})
        workdays = [d for d in DAYS if d in workdays]
        week = {d: v for d, v in week.items() if v}
        changes: Dict[str, Any] = {}
        if workdays != [d for d in DAYS if d in work_days(gen)]:
            changes["general.work_days"] = workdays
        if week != (getattr(gen, "week", None) or {}):
            changes["general.week"] = week
        for key, value in changes.items():
            settings.set(key, value)
            setattr(gen, key.split(".", 1)[1], value)
        self.notes.append("Stored the usual week" + (": " + ", ".join(sorted(changes)) if changes else
                                                        " (it was already so)") + ".")
        if self.a.get("refresh_untouched", True):
            kinds = tuple(k for k, said in (("work", work_said), ("sleep", sleep_said)) if said)
            n = self._refresh_envelopes(kinds)
            self.notes.append(f"{n} untouched Work/Sleep span(s) in the next 14 days now follow it.")

    def _refresh_envelopes(self, kinds: tuple, days: int = 14) -> int:
        """Default Work and Sleep spans nobody changed by hand follow the new pattern (routines._refresh_envelopes)."""
        sched, db = self.ctx.scheduler, self.db
        first = _today(self.ctx)
        now_iso = _now_iso(self.ctx)
        scope = active_scope()
        changed = 0
        for k in range(days):
            d = first + timedelta(days=k)
            if not db.get_day_meta(d).routines_applied:
                continue
            fresh = {s.id: s for s in sched.routine_spans(d)}
            for kind in kinds:
                sid = f"routine-{d.isoformat()}-{kind}"
                with db._get_connection() as conn:
                    row = conn.execute("SELECT data, deleted FROM spans WHERE id = ?", (sid,)).fetchone()
                if row is None:
                    if sid in fresh:
                        db.upsert_span(fresh[sid], updated_at=now_iso)
                        changed += 1
                        if scope:
                            scope.tag_reason(f"p:{sid}", "replan_range")
                    continue
                stored = EventSpan.from_dict(json.loads(row["data"]))
                if row["deleted"] or stored.source != "routine" or stored.status != SpanStatus.PLANNED:
                    continue
                if sid not in fresh:
                    db.delete_span(sid, updated_at=now_iso)
                    changed += 1
                    if scope:
                        scope.tag_reason(f"p:{sid}", "replan_range")
                elif (fresh[sid].start_dt, fresh[sid].end_dt) != (stored.start_dt, stored.end_dt):
                    db.upsert_span(fresh[sid], updated_at=now_iso)
                    changed += 1
                    if scope:
                        scope.tag_reason(f"p:{sid}", "replan_range")
        return changed


def v_routine(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    with _config_guard(ctx, dry_run):
        run = _RoutineRun(args, ctx, undo_id, dry_run)
        if args["op"] == "list":
            return {"data": run.listed()}
        getattr(run, f"op_{args['op']}")()
    return {"notes": run.notes, "extra_conflicts": run.extra, "not_done": []}


# --- time_off --------------------------------------------------------------------------------------------------------

def _days_between(first: date, last: date, cap: int = 120) -> List[date]:
    out, d = [], first
    while d <= last and len(out) < cap:
        out.append(d)
        d += timedelta(days=1)
    return out


def v_time_off(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    from thirties_core import away_periods, days_off
    from thirties_core.on_site import OnSiteDays
    op = args["op"]
    db = ctx.scheduler.state_db
    today = _today(ctx)
    first = _day(ctx, args.get("from"))
    last = _day(ctx, args["to"]) if args.get("to") else None
    notes: List[str] = []
    now_iso = _now_iso(ctx)
    if last is not None and last < first:
        raise _bad("'to' comes before 'from'.")

    if op == "off":
        end = last or first
        days_off.add(db, first, end)
        removed = 0
        from thirties_core.plan_log import caused_by
        span_days = _days_between(first, end, cap=60)
        with caused_by("days off"):
            for d in span_days:
                plan = _stored_plan(ctx, d)
                for s in plan.spans:
                    if s.category == SpanCategory.WORK and s.source == "routine" and s.start_dt.date() == d:
                        db.delete_span(s.id, updated_at=now_iso)
                        removed += 1
        notes.append(f"Stored off-days {first.isoformat()}..{end.isoformat()}; removed {removed} Work span(s).")
        if (end - first).days + 1 > len(span_days):
            notes.append("Work was removed on the first 60 days only; later days lose it when they are built.")
    elif op == "back":
        if last is None:
            freed = days_off.end_from(db, first)
        else:
            freed = []
            keep = []
            for r in days_off.ranges(db):
                a, b = date.fromisoformat(r["start"]), date.fromisoformat(r["end"])
                if b < first or a > last:
                    keep.append(r)
                    continue
                d = max(a, first)
                while d <= min(b, last):
                    freed.append(d)
                    d += timedelta(days=1)
                if a < first:
                    keep.append({**r, "end": (first - timedelta(days=1)).isoformat()})
                if b > last:
                    keep.append({**r, "start": (last + timedelta(days=1)).isoformat()})
            days_off._save(db, keep)
        restored = days_off.restore_work(ctx.scheduler, [d for d in freed if d >= today])
        notes.append(f"{len(freed)} day(s) are no longer days off; default Work restored on {len(restored)}.")
    elif op == "away":
        if last is None:
            raise _bad("time_off(op='away') needs 'to' (the last day away).")
        items = away_periods.periods(db)
        mine = next((p for p in items if p["start"] <= last.isoformat() and first.isoformat() <= p["end"]), None)
        if mine is None:
            import uuid
            mine = {"id": uuid.uuid4().hex[:12], "paused": [], "back_at": "", "place": "", "note": ""}
            items.append(mine)
        mine.update({"start": first.isoformat(), "end": last.isoformat()})
        away_periods._save(db, items)
        notes.append(f"Away {first.isoformat()} to {last.isoformat()} stored. Nothing on the plan changed.")
    elif op == "end_away":
        items = away_periods.periods(db)
        target = away_periods.on(db, today) or next((p for p in items if p["start"] > today.isoformat()), None)
        if target is None:
            raise _bad("No away period is stored for today or later.")
        if target["start"] >= today.isoformat():
            items = [p for p in items if p["id"] != target["id"]]
        else:
            for p in items:
                if p["id"] == target["id"]:
                    p["end"], p["back_at"] = (today - timedelta(days=1)).isoformat(), ""
        away_periods._save(db, items)
        paused = [x.get("name", "") for x in target.get("paused") or []]
        notes.append("The away period ended; nothing was re-placed on today."
                     + (" Resumes: " + ", ".join(p for p in paused if p) + "." if paused else ""))
    elif op in ("pause", "unpause"):
        names = [str(n).strip() for n in (args.get("what") or []) if str(n).strip()]
        if not names:
            raise _bad(f"time_off(op={op!r}) needs 'what' (routine/item names).")
        p = away_periods.current_or_next(db, today)
        if p is None:
            raise _bad("No away period is stored: use time_off(op='away') first.")
        items = away_periods.periods(db)
        mine = next(x for x in items if x["id"] == p["id"])
        from thirties_core.step_times import key as step_key
        if op == "pause":
            entries = [_pause_entry(ctx, n) for n in names]
            have = {step_key(x["name"]) for x in mine.get("paused") or []}
            mine["paused"] = (mine.get("paused") or []) + [e for e in entries if step_key(e["name"]) not in have]
            notes.append("Paused through " + mine["end"] + ": " + ", ".join(e["name"] for e in entries)
                         + "; existing spans unchanged.")
        else:
            gone = {step_key(n) for n in names}
            mine["paused"] = [x for x in mine.get("paused") or [] if step_key(x["name"]) not in gone]
            notes.append("No longer paused: " + ", ".join(names) + ".")
        away_periods._save(db, items)
    elif op in ("on_site", "off_site"):
        store = OnSiteDays(db)
        end = last or first
        for d in _days_between(first, end):
            store.set(d, op == "on_site")
        notes.append(f"{'On site' if op == 'on_site' else 'Off site'} {first.isoformat()}"
                     + (f" to {end.isoformat()}" if end != first else "") + " recorded; existing spans unchanged.")
    return {"notes": notes, "extra_conflicts": [], "not_done": []}


def _pause_entry(ctx: VerbContext, name: str) -> Dict[str, Any]:
    """What a pause names: a routine (with its steps, if it has any), or otherwise the item by its name."""
    from thirties_core.routines import RoutineBook
    from thirties_core.step_times import key as step_key
    run = _RoutineRun({}, ctx, "", False)
    try:
        note = run.routine_note(name)
        rec = RoutineBook(run.db).get(str(note["id"]), str(note.get("title") or ""))
        keys = {step_key(s) for s in run.steps(note)} | {step_key(i) for p in rec.parts for i in p.get("items", [])}
        return {"kind": "routine", "name": str(note["title"]), "keys": sorted(k for k in keys if k)}
    except VerbError:
        pass
    return {"kind": "item", "name": name.strip(), "keys": [step_key(name)]}


# --- remind ----------------------------------------------------------------------------------------------------------

def v_remind(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    from thirties_core.memory import ReminderStore
    op = args["op"]
    db = ctx.scheduler.state_db
    notes: List[str] = []
    store = ReminderStore(db)
    if op == "set":
        text = str(_need(args, "text", "remind(op='set')")).strip()
        day = _day(ctx, args.get("day"))
        plan = _bounds(ctx, day)
        due = _parse_at(_need(args, "at", "remind(op='set')"), plan)
        if due <= _frozen_now(ctx):
            raise _bad(f"{fmt_hhmm(due)} on {day.isoformat()} has already passed.")
        span_id = ""
        span: Optional[EventSpan] = None
        if args.get("also_place"):
            minutes = parse_minutes(args["minutes"]) if args.get("minutes") else 15
            span = EventSpan(new_span_id(), text, due, due + timedelta(minutes=minutes), SpanCategory.ACTIVITY)
            db.upsert_span(span, updated_at=_now_iso(ctx))  # overlap='leave': nothing else moves
            span_id = span.id
        rem = store.add(due, text, span_id=span_id)
        notes.append(f"Reminder r:{rem.id} set for {day.isoformat()} {fmt_hhmm(due)}"
                     + (f" and placed as p:{span_id}" if span_id else " (a ping only; nothing was placed)") + ".")
        if span is not None and day == _today(ctx):
            ops.add_today_copy(ctx, span, undo_id=undo_id)
    elif op == "cancel":
        ref = strip_prefix(str(_need(args, "id", "remind(op='cancel')")))[1]
        pending = store.pending()
        found = next((r for r in pending if r.id == ref), None)
        if found is None:
            raise VerbError(ERR_UNKNOWN_ID, f"No pending reminder r:{ref}.",
                            candidates=[{"id": f"r:{r.id}", "text": r.text, "due": r.due.isoformat()}
                                        for r in pending[:5]])
        store.set_state(found.id, "cancelled")
        notes.append(f"Cancelled reminder r:{found.id}.")
    else:  # check_on
        from thirties_core.contextual import ContextualFlags
        item = _need(args, "item", "remind(op='check_on')")
        _, span = _span_ref(ctx, item)
        flag = args.get("on", True) is not False
        ContextualFlags(db).set(span.id, flag)
        notes.append(f"Check-in at the start of p:{span.id} turned {'on' if flag else 'off'}.")
    return {"notes": notes, "extra_conflicts": [], "not_done": []}


# --- quiet -----------------------------------------------------------------------------------------------------------

def v_quiet(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    from thirties_core import holds
    from thirties_core.memory import CheckinMutes
    op = args["op"]
    db = ctx.scheduler.state_db
    now = _frozen_now(ctx)
    today = _today(ctx)
    plan = _bounds(ctx, today)
    notes: List[str] = []
    until = str(args.get("until") or "").strip()
    span = None
    if args.get("item"):
        _, span = _span_ref(ctx, args["item"], today)
    if op == "hold":
        ends = plan.day_end
        span_id, title = "", ""
        if until.startswith("done:"):
            _, span = _span_ref(ctx, until[5:], today)
        if span is not None:
            span_id, title = span.id, span.title
        if until and until != "user_writes" and not until.startswith("done:"):
            ends = min(_parse_until(until, plan, now), plan.day_end)  # never past the day
        data = holds.start(db, now, ends, span_id, title, "")
        if until and until != "user_writes" and not until.startswith("done:"):
            data["clock"] = True
        if until == "user_writes":
            data["until_user"] = True
        db.set_sync_meta(holds.KEY, json.dumps(data))
        what = ("until p:" + span_id + " is marked" if span_id else
                "until the user writes" if until == "user_writes" else f"until {ends.strftime('%H:%M')}")
        notes.append(f"Holding all messages {what}.")
    elif op == "end":
        ended = holds.end(db, now, "asked")
        notes.append("Messages are back on." if ended else "Messages weren't on hold.")
    elif op == "mute":
        mutes = CheckinMutes(db)
        if until:
            end = _parse_until(until, plan, now)
        else:
            end = now + timedelta(days=2) if span is not None else plan.day_end
        mutes.mute(end, span.id if span is not None else "")
        notes.append(("Check-ins about p:" + span.id if span is not None else "All check-ins")
                     + f" are muted until {end.strftime('%Y-%m-%d %H:%M')}.")
    else:  # unmute
        ended = CheckinMutes(db).unmute(now, span.id if span is not None else None)
        notes.append(f"Ended {ended} mute(s).")
    return {"notes": notes, "extra_conflicts": [], "not_done": []}


# --- memory ----------------------------------------------------------------------------------------------------------

def v_memory(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    from thirties_core.memory import MemoryStore, ProfileStore
    op = args["op"]
    db = ctx.scheduler.state_db
    today = _today(ctx)
    notes: List[str] = []
    if op == "remember":
        saved = MemoryStore(db).add(str(_need(args, "text", "memory(op='remember')")))
        notes.append(f"Remembered as m:{saved.id}.")
    elif op == "forget":
        ref = strip_prefix(str(_need(args, "id", "memory(op='forget')")))[1]
        if not MemoryStore(db).forget(ref):
            raise VerbError(ERR_UNKNOWN_ID, f"No memory note m:{ref}.")
        notes.append(f"Forgot m:{ref}.")
    elif op == "profile":
        from thirties_core.goals import GOAL_SECTIONS, dated, stamp_new_lines
        name = PROFILE_SECTION_NAMES.get(str(_need(args, "section", "memory(op='profile')")))
        if name is None:
            raise _bad("Unrecognized section; valid keys: " + ", ".join(PROFILE_SECTION_NAMES) + ".")
        text = str(_need(args, "text", "memory(op='profile')"))
        profile = ProfileStore(db)
        if args.get("replace"):
            content = stamp_new_lines(profile.sections().get(name, ""), text, today) if name in GOAL_SECTIONS else text
            profile.set_section(name, content)
            notes.append(f"Rewrote the {name!r} section of the profile.")
        else:
            profile.append(name, dated(text, today) if name in GOAL_SECTIONS else text)
            notes.append(f"Added to {name!r} in the profile.")
    elif op == "goal":
        from thirties_core.goals import check_goal
        profile = ProfileStore(db)
        section, content, said = _call(check_goal, profile.sections(), str(_need(args, "text", "memory(op='goal')")),
                                       str(args.get("state") or "current"), today)
        profile.set_section(section, content)
        notes.append(said)
    elif op == "save_rule":
        text = " ".join(str(_need(args, "text", "memory(op='save_rule')")).split())
        profile = ProfileStore(db)
        current = profile.sections().get(RULES_SECTION, "")
        top = max((int(m.group(1)) for m in (_RULE_LINE_RE.match(line) for line in current.splitlines()) if m),
                  default=0)
        profile.append(RULES_SECTION, f"- R{top + 1}: {text} (saved {today.isoformat()})")
        notes.append(f"Saved rule R{top + 1}.")
    elif op == "remove_rule":
        rid = str(_need(args, "id", "memory(op='remove_rule')")).strip().upper()
        if not re.fullmatch(r"R\d+", rid):
            raise _bad("Rule id must start with R followed by digits.")
        profile = ProfileStore(db)
        lines = profile.sections().get(RULES_SECTION, "").splitlines()
        kept = [line for line in lines if not (_RULE_LINE_RE.match(line) and f"R{_RULE_LINE_RE.match(line).group(1)}" == rid)]
        if len(kept) == len(lines):
            raise VerbError(ERR_UNKNOWN_ID, f"No saved rule {rid}.")
        profile.set_section(RULES_SECTION, "\n".join(kept))
        notes.append(f"Dropped rule {rid}.")
    elif op == "learned":
        text = str(_need(args, "text", "memory(op='learned')"))
        n = sum(1 for line in text.splitlines() if line.strip())
        if n > MAX_LEARNED_LINES:
            raise _bad(f"What's learned is at most {MAX_LEARNED_LINES} lines; this has {n}.")
        ProfileStore(db).set_section(LEARNED_SECTION, text)
        notes.append(f"Replaced the {LEARNED_SECTION!r} section ({n} line(s)).")
    else:  # dev_note
        from thirties_core.engineer_notes import EngineerNotes
        store = EngineerNotes(db)
        if dry_run:
            store.write_file = lambda: None  # a dry run never writes the file copy
        note = store.add(str(_need(args, "text", "memory(op='dev_note')")), message=ctx.message or "",
                         via=ctx.brain or "verb")
        notes.append(f"Kept developer note {note.id}.")
    return {"notes": notes, "extra_conflicts": [], "not_done": []}


# --- calendar --------------------------------------------------------------------------------------------------------

def v_calendar(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    from thirties_core import not_yours
    from thirties_core.calendar_engine import series_key
    op = args["op"]
    db = ctx.scheduler.state_db
    today = _today(ctx)
    plan, span = _span_ref(ctx, _need(args, "event", f"calendar(op={op!r})"), today)
    notes: List[str] = []
    if op in ("accept", "decline"):
        if span.source != "calendar":
            raise _bad(f"p:{span.id} is not a calendar event.")
        if args.get("series") is not None:
            whole = bool(args["series"])
        else:
            from thirties_core.others_events import default_series
            whole = bool(default_series(span, None))
        key = series_key(span.source_event_id or span.id) if whole else (span.source_event_id or span.id)
        decision = "attend" if op == "accept" else ("not_mine" if whole else "decline")
        db.set_event_decision(key, decision, _now_iso(ctx))
        notes.append(f"{'Accepted' if op == 'accept' else 'Declined'} p:{span.id}"
                     + (" for the whole series" if whole else "") + ".")
    else:
        key = span.source_event_id or span.id
        hidden_key = not_yours.HIDDEN_KEY.format(day=plan.target_date.isoformat())
        current = not_yours.hidden(db, plan.target_date)
        if op == "hide_today":
            if not span.shown_only:
                raise _bad(f"p:{span.id} is on the user's own plan; only someone else's events are hidden.")
            db.set_sync_meta(hidden_key, json.dumps(sorted(set(current) | {key})))
            notes.append(f"Hid p:{span.id} for {plan.target_date.isoformat()}.")
        else:
            db.set_sync_meta(hidden_key, json.dumps(sorted(set(current) - {key})))
            notes.append(f"Showing p:{span.id} again on {plan.target_date.isoformat()}.")
    return {"notes": notes, "extra_conflicts": [], "not_done": []}


# --- settings --------------------------------------------------------------------------------------------------------

_SETTING_KEYS = {
    "reply_extras": {"part", "show", "for_today"},
    "sun_notices": {"sunrise", "sunset"},
    "calendar_mode": {"calendar", "mode", "whose"},
    "effort_unit": {"unit", "minutes", "length"},
    "list_settings": {"note", "one_off", "one_off_notes", "done_note"},
    "project_part": {"name", "project", "remove"},
    "epic": {"action", "name", "items", "lists"},
    "keep_in_touch": {"person", "every_days", "every", "stop"},
    "log_contact": {"person", "day", "how", "note"},
    "rush_tickets": {"on", "theatre", "listing", "terms"},
}


def v_settings(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    key = args["key"]
    value = args.get("value") or {}
    unknown = sorted(set(value) - _SETTING_KEYS[key])
    if unknown:
        raise _bad(f"settings key {key!r} doesn't take: {', '.join(unknown)}.")
    db = ctx.scheduler.state_db
    notes: List[str] = []
    with _config_guard(ctx, dry_run):
        out = _SETTING_HANDLERS[key](value, ctx, db, undo_id, dry_run)
    if out:
        notes.append(str(out))
    return {"notes": notes, "extra_conflicts": [], "not_done": []}


def _s_reply_extras(v: Dict[str, Any], ctx: VerbContext, db: Any, undo_id: str, dry_run: bool) -> str:
    from thirties_core.reply_extras import NotAsked, asked, set_extras
    from thirties_core.settings import settings_for
    show = str(v.get("show") or "")
    try:
        for_today = asked(ctx.message, show, v.get("for_today"))
    except NotAsked as e:
        raise VerbError(ERR_BAD_ARGS, str(e)) from e
    return _call(set_extras, ctx.scheduler.config, settings_for(db), db, _today(ctx), str(v.get("part") or ""),
                 show, for_today)


def _s_sun_notices(v: Dict[str, Any], ctx: VerbContext, db: Any, undo_id: str, dry_run: bool) -> str:
    from thirties_core.settings import settings_for
    from thirties_core.sun_notices import set_sun_notices
    return _call(set_sun_notices, ctx.scheduler.config, settings_for(db), v.get("sunrise"), v.get("sunset"))


def _s_calendar_mode(v: Dict[str, Any], ctx: VerbContext, db: Any, undo_id: str, dry_run: bool) -> str:
    from thirties_core.calendar_modes import set_calendar_mode
    from thirties_core.settings import settings_for
    return _call(set_calendar_mode, ctx.scheduler, settings_for(db), v.get("calendar"), v.get("mode"),
                 plan=_bounds(ctx, _today(ctx)), whose=v.get("whose"))


def _s_effort_unit(v: Dict[str, Any], ctx: VerbContext, db: Any, undo_id: str, dry_run: bool) -> str:
    from thirties_core.efforts import set_unit
    length = v.get("minutes", v.get("length"))
    return _call(set_unit, db, str(v.get("unit") or ""), length)


def _s_list_settings(v: Dict[str, Any], ctx: VerbContext, db: Any, undo_id: str, dry_run: bool) -> str:
    from thirties_core import list_settings as ls
    from thirties_core.lists import ListCatalog
    said: List[str] = []
    one_off = v.get("one_off", v.get("one_off_notes"))
    done_note = v.get("done_note", v.get("note") if one_off in (None, "") else None)
    if one_off not in (None, ""):
        _call(ls.set_one_off_mode, db, str(one_off))
        said.append(f"one-off notes: {ls.ONE_OFF_CHOICES[ls.one_off_mode(db)]}")
    if done_note not in (None, ""):
        if str(done_note).strip().lower() in ("monthly", "default", "none", "thirties"):
            ls.set_done_note(db)
            said.append("done items go to a Done note for each month")
        else:
            run = _ListsRun({}, ctx, "", False)
            note = run.resolve_note(str(done_note))
            had = ListCatalog(db).roles().get(str(note["id"])) or {}
            if had.get("role") not in ("ignore", "reference", None):
                raise _bad(f"{note['title']} is one of the lists ({had.get('role')}); done items go in a note of "
                           "their own.")
            ls.set_done_note(db, str(note["id"]), str(note.get("title") or ""))
            said.append(f"done items go to {note.get('title')}")
    if not said:
        raise _bad("Provide one_off or done_note to update.")
    return "Set: " + "; ".join(said) + "."


def _s_project_part(v: Dict[str, Any], ctx: VerbContext, db: Any, undo_id: str, dry_run: bool) -> str:
    from thirties_core.project_tools import ProjectTools
    return _call(ProjectTools(_assistant(ctx, "settings(key='project_part')")).set_project_part,
                 name=str(v.get("name") or ""), project=str(v.get("project") or ""), remove=bool(v.get("remove")))


def _s_epic(v: Dict[str, Any], ctx: VerbContext, db: Any, undo_id: str, dry_run: bool) -> str:
    from thirties_core.project_tools import ProjectTools
    action = str(v.get("action") or "add")
    if action not in ("add", "remove", "delete"):
        raise _bad("epic action is add, remove or delete.")
    items = v.get("items") or []
    tools = ProjectTools(_assistant(ctx, "settings(key='epic')"))
    kwargs: Dict[str, Any] = {"epic": str(v.get("name") or "")}
    if action == "delete":
        kwargs["delete"] = True
    elif action == "remove":
        kwargs["remove"] = items
    else:
        kwargs["items"] = items
        if v.get("lists"):
            kwargs["lists"] = v["lists"]
    return _call(tools.set_epic, **kwargs)


def _s_keep_in_touch(v: Dict[str, Any], ctx: VerbContext, db: Any, undo_id: str, dry_run: bool) -> str:
    from thirties_core.people import keep_in_touch
    a = _assistant(ctx, "settings(key='keep_in_touch')")
    every = v.get("every") if v.get("every") else (f"every {int(v['every_days'])} days" if v.get("every_days") else None)
    return _call(keep_in_touch, a, person=str(v.get("person") or ""), every=every, stop=bool(v.get("stop")))


def _s_log_contact(v: Dict[str, Any], ctx: VerbContext, db: Any, undo_id: str, dry_run: bool) -> str:
    from thirties_core.people import log_contact
    a = _assistant(ctx, "settings(key='log_contact')")
    return _call(log_contact, a, person=str(v.get("person") or ""), how=str(v.get("how") or "seen"),
                 when=v.get("day"), note=str(v.get("note") or ""))


def _s_rush_tickets(v: Dict[str, Any], ctx: VerbContext, db: Any, undo_id: str, dry_run: bool) -> str:
    from thirties_core import tickets
    from thirties_core.settings import Settings
    settings = Settings(db)
    listing = str(v.get("listing") or "").strip()
    if listing and not re.match(r"https?://[^\s/]+\.[^\s]+$", listing):
        raise _bad(f"{listing!r} isn't a web address.")
    for key, value in ((tickets.THEATRE_SETTING, v.get("theatre")), (tickets.URL_SETTING, listing),
                       (tickets.TERMS_SETTING, v.get("terms"))):
        if str(value or "").strip():
            settings.set(key, str(value).strip())
    if "on" not in v:
        raise _bad("settings(key='rush_tickets') needs value.on (true or false).")
    on = bool(v["on"])
    settings.set(tickets.SETTING, on)
    name = tickets.theatre_name(settings)
    return f"The daily rush-ticket check for {name} is {'on' if on else 'off'}."


_SETTING_HANDLERS = {
    "reply_extras": _s_reply_extras,
    "sun_notices": _s_sun_notices,
    "calendar_mode": _s_calendar_mode,
    "effort_unit": _s_effort_unit,
    "list_settings": _s_list_settings,
    "project_part": _s_project_part,
    "epic": _s_epic,
    "keep_in_touch": _s_keep_in_touch,
    "log_contact": _s_log_contact,
    "rush_tickets": _s_rush_tickets,
}


__all__ = ["v_period", "v_routine", "v_time_off", "v_remind", "v_quiet", "v_memory", "v_calendar", "v_settings"]
