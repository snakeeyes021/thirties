"""Read verbs: `look`, `find`, `history`, `world`.

They run in a read-only scope that always rolls back, so nothing a read touches can persist. Every value is
derived from stored data: marks, facts, ids and times. Ignored notes (role `ignore`) are never read or returned.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.memory import is_internal
from thirties_core.models import DayPlan, EventSpan, SpanCategory, SpanStatus
from thirties_core.verbs import ops
from thirties_core.verbs.envelope import (
    ERR_UNKNOWN_ID,
    ERR_UNSUPPORTED,
    VerbContext,
    VerbError,
    fmt_hhmm,
    end_on,
    parse_day,
    strip_prefix,
    time_on,
)
from thirties_core.verbs.plan import (
    HEX16,
    PLANNABLE,
    Facts,
    NoteIndex,
    bad,
    clip,
    gen_of,
    is_calendar,
    is_envelope,
    now_of,
    span_day,
    today_of,
)

logger = logging.getLogger(__name__)

IF_TIME_HEADING = "If there's time"


# ----------------------------------------------------------------------------
# look
# ----------------------------------------------------------------------------

def _block_label(plan: DayPlan, span: EventSpan) -> Optional[str]:
    try:
        a = plan.block_at(span.start_dt)
        b = plan.block_at(span.end_dt - timedelta(seconds=1))
    except Exception:
        return None
    if a is None:  # before sunrise, where the numbers start
        return None
    if b is None or b.number == a.number:
        return f"#{a.number:02d}"
    n1, n2 = a.number, b.number
    return f"#{n1:02d}–#{n2:02d}"


def _facts_view(span: EventSpan, fx: Facts, day_start: datetime) -> Dict[str, Any]:
    sf = fx.span(span.id)
    out: Dict[str, Any] = {}
    if sf.after:
        out["after"] = [f"p:{i}" for i in sf.after]
    if sf.before:
        out["before"] = [f"p:{i}" for i in sf.before]
    if sf.not_before:
        out["not_before"] = fmt_hhmm(sf.not_before)
    if sf.done_by:
        out["done_by"] = fmt_hhmm(sf.done_by)
    if sf.daylight:
        out["daylight"] = True
    if sf.anchored:
        out["stays_put"] = True
    if sf.exact_time:
        out["exact_time"] = True
    if not is_envelope(span):
        la = fx.lasting(span)
        if la.minutes:
            out["minutes"] = la.minutes
        if la.fixed_at:
            out["fixed_at"] = la.fixed_at
        if la.not_before and "not_before" not in out:
            out["not_before"] = la.not_before
        if la.after:
            out["after_names"] = list(la.after)
        if la.goes_with:
            out["goes_with"] = list(la.goes_with)
        if la.daylight:
            out["daylight"] = True
        if la.exclusive:
            out["exclusive"] = True
        if la.travel:
            out["travel_minutes"] = la.travel
        if la.time_set_by:
            out["time_set_by"] = la.time_set_by
        if la.relies_on:
            out["relies_on"] = la.relies_on
    if fx.user_placed(span):
        out["placed_by_user"] = True
    return out


def _item_view(span: EventSpan, plan: DayPlan, fx: Facts, shares: Dict[str, List[str]]) -> Dict[str, Any]:
    mark = fx.mark(span)
    d: Dict[str, Any] = {
        "id": f"p:{span.id}",
        "title": span.title,
        "start": fmt_hhmm(span.start_dt),
        "end": fmt_hhmm(span.end_dt),
        "block": _block_label(plan, span),
        "mark": mark,
        "status": span.status.value,
    }
    if span.start_dt.date() > plan.target_date:
        d["after_midnight"] = True
        d["date"] = span.start_dt.date().isoformat()
    if span.actual_start is not None:
        d["started_at"] = fmt_hhmm(span.actual_start)
    if span.category == SpanCategory.WORK and span.actual_end is not None:  # its start and end stay the planned ones
        d["ended_at"] = fmt_hhmm(span.actual_end)
    if span.expected_end is not None:
        d["expected_end"] = fmt_hhmm(span.expected_end)
    facts = _facts_view(span, fx, plan.day_start)
    if facts:
        d["facts"] = facts
    if span.task_id and HEX16.match(span.task_id):
        d["line"] = f"l:{span.task_id}"
    if mark == "tied":
        d["tied_to"] = [f"p:{i}" for i in fx.ties(span)]
    if shares.get(span.id):
        d["shares_with"] = [f"p:{i}" for i in shares[span.id]]
    return d


def _shares_for(ctx: VerbContext, day: date) -> Dict[str, List[str]]:
    from thirties_core.verbs.report import _load_day_shares

    out: Dict[str, List[str]] = {}
    for a, b in _load_day_shares(ctx.scheduler.state_db, day.isoformat()):
        out.setdefault(a, []).append(b)
        out.setdefault(b, []).append(a)
    return out


def _free_view(plan: DayPlan, lo: datetime, hi: datetime, *, min_minutes: int = 0, daylight: bool = False
               ) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for a, b in ops.open_stretches(plan, lo, hi, exclude_work=True):
        if daylight:
            c = clip((a, b), plan.sunrise, plan.sunset)
            if c is None:
                continue
            a, b = c
        minutes = int((b - a).total_seconds() // 60)
        if minutes < max(1, min_minutes):
            continue
        sun = clip((a, b), plan.sunrise, plan.sunset)
        out.append({"start": fmt_hhmm(a), "end": fmt_hhmm(b), "minutes": minutes,
                    "daylight_minutes": int((sun[1] - sun[0]).total_seconds() // 60) if sun else 0})
    return out


def _leftovers(ctx: VerbContext, plan: DayPlan, now: datetime, live: bool) -> List[Dict[str, Any]]:
    """Open or skipped items from the three days before this one that aren't planned again on it."""
    db = ctx.scheduler.state_db
    planned_now = {s.task_id for s in plan.spans if s.task_id and s.status != SpanStatus.SKIPPED}
    planned_titles = {s.title.strip().lower() for s in plan.spans if s.status != SpanStatus.SKIPPED}
    done_ids: Dict[str, datetime] = {}
    done_titles: Dict[str, datetime] = {}
    for d in list(db.get_spans_between(plan.day_start - timedelta(days=3), plan.day_end)) + list(plan.spans):
        if d.status != SpanStatus.DONE:
            continue
        stamp = d.actual_end or d.actual_start or d.start_dt
        if d.task_id:
            done_ids[d.task_id] = max(stamp, done_ids.get(d.task_id, stamp))
        title_key = d.title.strip().lower()
        done_titles[title_key] = max(stamp, done_titles.get(title_key, stamp))
    index = NoteIndex(ctx)
    out: List[Dict[str, Any]] = []
    seen: set = set()
    earlier = db.get_spans_between(plan.day_start - timedelta(days=3), plan.reaches_from)  # not this morning's
    for s in sorted(earlier, key=lambda x: x.start_dt):
        if s.category not in PLANNABLE or s.shown_only or is_calendar(s):
            continue
        # Already finished later (by id or by title): never offered again as a leftover.
        title_key = s.title.strip().lower()
        finished = max([t for t in (done_ids.get(s.task_id or ""), done_titles.get(title_key)) if t is not None],
                       default=None)
        if finished is not None and finished >= s.start_dt:
            continue
        if s.status == SpanStatus.PLANNED and s.time_source not in ("running", "auto_done"):
            state = "unmarked"
        elif s.status == SpanStatus.SKIPPED:
            state = "skipped"
        else:
            continue
        key = s.task_id or s.title.strip().lower()
        if key in seen or s.task_id in planned_now or s.title.strip().lower() in planned_titles:
            continue
        seen.add(key)
        info = index.line(s.task_id) if s.task_id else None
        entry: Dict[str, Any] = {
            "id": f"p:{s.id}",
            "title": s.title,
            "from_day": span_day(ctx, s).isoformat(),
            "was": f"{fmt_hhmm(s.start_dt)}–{fmt_hhmm(s.end_dt)}",
            "status": state,
        }
        if s.task_id:
            entry["source"] = f"l:{s.task_id}"
        if info is not None:
            entry["note"] = info.note_title
            if info.path:
                entry["path"] = list(info.path)
        out.append(entry)
    return out + _if_time_left(ctx, plan, index, seen, planned_now, planned_titles, done_ids, done_titles)


def _if_time_left(ctx: VerbContext, plan: DayPlan, index: NoteIndex, seen: set, planned_ids: set, planned_titles: set,
                  done_ids: Dict[str, datetime], done_titles: Dict[str, datetime]) -> List[Dict[str, Any]]:
    """What was left under "If there's time" on those days: on no plan, so each goes by its line on a list."""
    from thirties_core.carry import if_time_leftovers
    from thirties_core.day_edges import canvas_start
    from thirties_core.if_time import is_listed, line_id_of
    from thirties_core.verbs.plan import gen_of

    today = index.role_note("today")
    gen = gen_of(ctx)
    out: List[Dict[str, Any]] = []
    for item in if_time_leftovers(ctx.scheduler.state_db, plan.target_date):
        if item["again"] and is_listed(today, item["title"]):
            item["task_id"] = ""  # its own list has it as done: the line still under the heading stands for it
        if not item["task_id"] and today is None:
            continue
        low = item["title"].strip().lower()
        info = index.line(item["task_id"] or line_id_of(ctx.scheduler.state_db, today, item["title"]))
        item_start = canvas_start(gen, date.fromisoformat(item["day"]))[0]
        finished = max((t for t in (done_ids.get(item["task_id"]), done_titles.get(low)) if t is not None),
                       default=None)
        if info is None or info.done or {info.id, low} & seen or info.id in planned_ids or low in planned_titles \
                or (finished is not None and finished >= item_start):
            continue
        out.append({"id": info.ref, "title": item["title"], "from_day": item["day"], "was": "if there's time",
                    "status": "unmarked", "source": info.ref, "note": info.note_title,
                    **({"path": list(info.path)} if info.path else {})})
    return out


def _if_time(ctx: VerbContext, index: NoteIndex, plan: Optional[DayPlan] = None) -> List[Dict[str, Any]]:
    from thirties_core.verbs.plan import open_line_titles

    note = index.role_note("today")
    if note is None:
        return []
    body = str(note.get("body") or "")
    titles = open_line_titles(body, section=IF_TIME_HEADING)
    if titles:  # today's only: an earlier day's are leftovers (if_time_days.py)
        from thirties_core.if_time_days import days_of, key
        from thirties_core.verbs.plan import gen_of

        today = today_of(ctx)
        days = days_of(ctx.scheduler.state_db, gen_of(ctx), note, today, remember=False)
        titles = [t for t in titles if key(t) in days and days[key(t)] >= today]
    planned_titles: set = set()
    planned_ids: set = set()
    if plan is not None:
        for s in plan.spans:
            if s.status == SpanStatus.PLANNED and not s.shown_only:
                planned_titles.add(s.title.strip().lower())
                if s.task_id:
                    planned_ids.add(s.task_id)
    links = None
    if planned_ids:
        try:
            from thirties_core.today import TodayLinks
            links = TodayLinks(ctx.scheduler.state_db)
        except Exception:
            links = None
    by_text = {info.text.lower(): info for info in index.lines if info.note_id == note["id"] and not info.done}
    out = []
    for t in titles:
        low = t.strip().lower()
        if low in planned_titles:
            continue
        if links is not None:
            home = links.home_of(t)
            if home and home.get("home_id") in planned_ids:
                continue
        info = by_text.get(t.lower())
        if info is not None and info.id in planned_ids:
            continue
        out.append({"text": t, **({"line": info.ref} if info is not None and info.id else {})})
    return out


def _routine_groups(ctx: VerbContext) -> Dict[str, List[str]]:
    """Routine name -> its step titles, so back-to-back steps read as one line (best effort; none without routines)."""
    a = getattr(ctx, "assistant_tools", None)
    if a is None or not hasattr(a, "_routines"):
        return {}
    try:
        from thirties_core.routines import RoutineBook

        book = RoutineBook(ctx.scheduler.state_db)
        out: Dict[str, List[str]] = {}
        for note in a._routines():
            titles = [str(i) for p in book.get(note["id"], note["title"]).parts for i in p.get("items", [])]
            if titles:
                out[str(note["title"])] = titles
        return out
    except Exception as e:
        logger.debug("routine groups unavailable: %s", e)
        return {}


def _schedule_view(ctx: VerbContext, plan: DayPlan, day: date, today: date, now: datetime, live: bool
                   ) -> Dict[str, Any]:
    """The standard schedule text in the user's own format (schedule_format.py): the plan's facts, laid out."""
    from thirties_core.facts import SpanFacts
    from thirties_core.schedule_format import load_schedule_format, schedule_data

    fmt = load_schedule_format(ctx.scheduler.state_db)
    when = now if live else (plan.begins if day > today else plan.day_end)
    if_time = [str(x["text"]) for x in _if_time(ctx, NoteIndex(ctx), plan)] if day == today else []
    exact_ids = SpanFacts(ctx.scheduler.state_db).exact_time_ids()
    view = schedule_data(plan, when, fmt, if_time_items=if_time, routine_groups=_routine_groups(ctx),
                         exact_ids=exact_ids)
    return {"text": view["text"], "format": view["format"], "items": view["items"], "if_time": if_time}


def v_look(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    now = now_of(ctx)
    today = today_of(ctx, now)
    day = parse_day(args.get("day"), today)
    plan, pending = ctx.scheduler.build_day_plan(day)
    scope = args.get("scope") or "plan"
    fx = Facts(ctx)
    live = day == today and plan.holds(now)
    shares = _shares_for(ctx, day)
    visible = [s for s in plan.spans if not s.shown_only]

    data: Dict[str, Any] = {
        "day": day.isoformat(),
        "now": fmt_hhmm(now),
        "sun": {"rise": fmt_hhmm(plan.sunrise), "set": fmt_hhmm(plan.sunset)},
        "scope": scope,
        "items": [],
        "free": [],
    }

    if scope in ("plan", "after_now", "unmarked", "calendar"):
        chosen = visible
        if scope == "after_now":
            chosen = [s for s in visible if s.end_dt > now] if live else (visible if day > today else [])
        elif scope == "unmarked":
            chosen = [s for s in visible if s.status == SpanStatus.PLANNED and s.category in PLANNABLE
                      and s.time_source not in ("running", "auto_done") and s.end_dt <= now]
        elif scope == "calendar":
            chosen = [s for s in visible if is_calendar(s)]
        data["items"] = [_item_view(s, plan, fx, shares) for s in sorted(chosen, key=lambda x: x.start_dt)]

    if scope in ("plan", "after_now", "open_time"):
        lo = now.replace(second=0, microsecond=0) if live else plan.begins
        if args.get("after"):
            lo = time_on(args["after"], plan, now if live else None)
        hi = end_on(args["before"], plan, lo, now if live else None) if args.get("before") else ops.sleep_start_of(plan)
        data["free"] = _free_view(plan, lo, hi, min_minutes=int(args.get("min_minutes") or 0),
                                  daylight=bool(args.get("daylight"))) if hi > lo else []

    if scope == "schedule":
        data.update(_schedule_view(ctx, plan, day, today, now, live))
    if scope == "leftovers":
        data["leftovers"] = _leftovers(ctx, plan, now, live)
    if scope == "calendar":
        data["invites"] = [{"id": f"p:{s.id}", "title": s.title, "start": fmt_hhmm(s.start_dt),
                            "end": fmt_hhmm(s.end_dt), **({"whose": s.whose} if s.whose else {})}
                           for s in visible if s.tentative]
        data["holidays"] = list(getattr(plan, "holidays", []) or [])
    if scope == "if_time":
        data["if_time"] = _if_time(ctx, NoteIndex(ctx), plan if day == today else None)
    if scope == "not_yours":
        from thirties_core import not_yours

        data["not_yours"] = [{"id": f"p:{s.id}", "title": s.title, "start": fmt_hhmm(s.start_dt),
                              "end": fmt_hhmm(s.end_dt), **({"whose": s.whose} if s.whose else {})}
                             for s in not_yours.listed(plan, ctx.scheduler.state_db)]
    if args.get("show_schedule"):
        data["show_schedule"] = True  # display-only flag handled by caller outside scope
    return {"data": data}


# ----------------------------------------------------------------------------
# find
# ----------------------------------------------------------------------------

def v_find(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    from thirties_core.horizons import HorizonCatalog
    from thirties_core.lists import ROLE_URGENCY
    from thirties_core.verbs.provenance import origin_of

    db = ctx.scheduler.state_db
    index = NoteIndex(ctx)  # ignored notes are excluded here, so they can never be returned
    include = set(args.get("include") or ["lists", "backlog"])
    limit = int(args.get("limit") or 20)
    text = str(args.get("text") or "").strip().lower()
    tokens = [t for t in text.split() if t]
    only_note: Optional[str] = None
    if args.get("note"):
        only_note = str(index.note_ref(args["note"])["id"])
    today = today_of(ctx)
    due_before = parse_day(args["due_before"], today).isoformat() if args.get("due_before") else ""
    urgencies = {}
    horizons = {}
    try:
        from thirties_core.lists import ListCatalog

        urgencies = ListCatalog(db).urgencies()
        horizons = HorizonCatalog(db).items()
    except Exception as e:
        logger.debug("urgency/horizon unreadable: %s", e)
    window_lo = ctx.scheduler.build_day_plan(today)[0].reaches_from
    on_plan: Dict[str, List[str]] = {}
    for s in db.get_spans_between(window_lo, window_lo + timedelta(days=3)):
        if s.task_id:
            on_plan.setdefault(s.task_id, []).append(f"p:{s.id}")

    items: List[Dict[str, Any]] = []
    for info in index.lines:
        role = info.role
        if role in ("ignore", "routine"):
            continue
        group = "backlog" if role == "backlog" else ("dropbox" if role == "dropbox" else "lists")
        if group not in include:
            continue
        if info.done and "done" not in include:
            continue
        if only_note and info.note_id != only_note:
            continue
        hay = " ".join([info.text] + info.path).lower()
        if tokens and not all(t in hay for t in tokens):
            continue
        urow = urgencies.get(info.id) or {}
        urgency = urow.get("urgency") or ROLE_URGENCY.get(role, "")
        due = urow.get("due") or ""
        horizon = (horizons.get(info.id) or {}).get("horizon", "")
        if args.get("urgency") and urgency != args["urgency"]:
            continue
        if args.get("horizon") and horizon != args["horizon"]:
            continue
        if due_before and not (due and due <= due_before):
            continue
        items.append({
            "id": info.ref,
            "text": info.text,
            "note": info.note_title,
            "path": " › ".join(info.path + [info.text]),
            "urgency": urgency,
            "due": due,
            "horizon": horizon,
            "done": info.done,
            "origin": origin_of(db, info.id, info.note_id, info.text),
            "on_plan": on_plan.get(info.id, []),
        })
        if len(items) >= limit:
            break
    data: Dict[str, Any] = {"items": items}
    if "reminders" in include:
        data["reminders"] = _reminders(ctx, tokens, limit)
    return {"data": data}


def _reminders(ctx: VerbContext, tokens: List[str], limit: int) -> List[Dict[str, Any]]:
    from thirties_core.memory import ReminderStore

    tz = ctx.scheduler.tz
    out = []
    for r in ReminderStore(ctx.scheduler.state_db).pending():
        if tokens and not all(t in r.text.lower() for t in tokens):
            continue
        out.append({"id": f"r:{r.id}", "text": r.text, "due": r.due.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
                    **({"item": f"p:{r.span_id}"} if r.span_id else {})})
    return out[:limit]


# ----------------------------------------------------------------------------
# history
# ----------------------------------------------------------------------------

def _assistant(ctx: VerbContext, plan: Optional[DayPlan] = None) -> Any:
    a = getattr(ctx, "assistant_tools", None)
    if a is not None:
        return a
    from thirties_core.plan_tools import PlanTools

    pt = getattr(ctx, "plan_tools", None)
    if pt is None:
        plan = plan or ctx.scheduler.build_day_plan(today_of(ctx))[0]
        pt = PlanTools(plan, [], ctx.scheduler, getattr(ctx, "services", None))
    if getattr(pt, "assistant", None) is None:
        raise VerbError(ERR_UNSUPPORTED, "That history isn't available here.")
    return pt.assistant


def _call_text(fn: Any, *a: Any, **kw: Any) -> str:
    from thirties_core.plan_tools import ToolError

    try:
        return str(fn(*a, **kw))
    except ToolError as e:
        raise bad(str(e))


def _rows(conn: Any, sql: str, params: Tuple[Any, ...] = ()) -> List[Dict[str, Any]]:
    """Rows as dicts; missing log tables yield an empty list."""
    import sqlite3

    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return []
        raise


def v_history(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    kind = args["kind"]
    now = now_of(ctx)
    today = today_of(ctx, now)
    db = ctx.scheduler.state_db
    days = int(args.get("days") or 0)
    d_from = parse_day(args["from"], today) if args.get("from") else None
    d_to = parse_day(args["to"], today) if args.get("to") else None
    query = str(args.get("query") or "").strip()
    ident = str(args.get("id") or "").strip()
    out: Dict[str, Any] = {"kind": kind}

    if kind == "talk":
        from thirties_core.memory import ConversationStore

        store = ConversationStore(db)
        if query:
            out["hits"] = [{"date": str(h.get("date")), "role": h.get("role"), "conversation": h.get("conversation_id"),
                            "text": str(h.get("text") or "")[:200]} for h in store.search(query)]
        else:
            start = d_from or today - timedelta(days=days or 7)
            out["conversations"] = [{"id": c.id, "day": c.plan_date.isoformat(), "title": c.title or "",
                                     "messages": c.user_turns, "summary": c.summary or ""}
                                    for c in store.between(start, d_to or today)]
    elif kind == "conversation":
        from thirties_core.memory import ConversationStore

        if not ident:
            raise bad("kind='conversation' needs id.")
        conv = ConversationStore(db).get(ident)
        if conv is None:
            raise VerbError(ERR_UNKNOWN_ID, f"No conversation {ident!r}.")
        out["day"] = conv.plan_date.isoformat()
        real = [{"role": m["role"], "text": m.get("content", "")} for m in conv.messages
                if m.get("role") in ("user", "assistant") and not is_internal(m)
                and str(m.get("content") or "").strip() != "[quiet]"]
        limit = max(1, int(args.get("limit") or 40))
        total = len(real)
        offset = max(0, int(args["offset"])) if args.get("offset") is not None else max(0, total - limit)
        out["messages"] = real[offset:offset + limit]
        out["total"] = total
        out["offset"] = offset
        out["truncated"] = offset > 0 or offset + limit < total
    elif kind == "stats":
        out["text"] = _call_text(_assistant(ctx).get_statistics, days or 60)
    elif kind == "week":
        out["text"] = _call_text(_assistant(ctx).week_overview, (d_from or today).isoformat(), days or 7)
    elif kind == "people":
        from thirties_core import people

        out["text"] = _call_text(people.overview, _assistant(ctx), query or ident)
    elif kind == "epic":
        from thirties_core.project_tools import ProjectTools

        a = _assistant(ctx)
        report = getattr(a, "epic_report", None) or ProjectTools(a).epic_report
        out["text"] = _call_text(report, query or ident)
    elif kind == "style":
        from thirties_core import task_style

        index = NoteIndex(ctx)
        titles = [i.text for i in index.lines if not i.done and i.role not in ("routine", "reference")]
        if query:
            titles = [t for t in titles if query.lower() in t.lower()] or titles
        out["style"] = task_style.style(titles)
        out["lines"] = task_style.describe(out["style"])
    elif kind == "item":
        out.update(_item_history(ctx, ident))
    elif kind == "changes":
        out["changes"] = _changes(ctx, d_from, d_to, days or 7, today)
    elif kind == "corrections":
        from thirties_core.verbs.journal import format_corrections_for_context, local_iso, recent_corrections

        tz = ctx.scheduler.tz
        out["text"] = format_corrections_for_context(db, days=days or 14, tz=tz)
        rows = []
        for row in recent_corrections(db, days=days or 14, limit=20):
            rec = {k: (v if isinstance(v, (int, float, type(None))) else str(v)) for k, v in row.items()}
            for ts_key in ("at", "call_at"):
                if rec.get(ts_key):
                    rec[ts_key] = local_iso(rec[ts_key], tz)
            rows.append(rec)
        out["corrections"] = rows
    else:
        raise bad(f"Unknown history kind {kind!r}.")
    return {"data": out}


def _changes(ctx: VerbContext, d_from: Optional[date], d_to: Optional[date], days: int, today: date
             ) -> List[Dict[str, Any]]:
    from thirties_core.verbs.journal import local_iso

    tz = ctx.scheduler.tz
    start = datetime.combine(d_from or today - timedelta(days=days), datetime.min.time(), tzinfo=tz)
    end = datetime.combine((d_to or today) + timedelta(days=1), datetime.min.time(), tzinfo=tz)
    with ctx.scheduler.state_db._get_connection() as conn:
        rows = _rows(conn, "SELECT undo_id, at, verb, summary, ok, dry_run, undone_by, corrects, origin FROM verb_calls "
                           "WHERE at >= ? AND at < ? ORDER BY at DESC LIMIT 200",
                     (start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()))
    return [{"undo_id": r["undo_id"], "at": local_iso(r["at"], tz), "verb": r["verb"], "summary": r["summary"],
             "ok": bool(r["ok"]), "dry_run": bool(r["dry_run"]), "undone": bool(r["undone_by"]),
             "origin": r["origin"], **({"corrects": r["corrects"]} if r["corrects"] else {})} for r in rows]


def _item_history(ctx: VerbContext, ident: str) -> Dict[str, Any]:
    from thirties_core.verbs.journal import local_iso

    if not ident:
        raise bad("kind='item' needs id (p:... or l:...).")
    db = ctx.scheduler.state_db
    tz = ctx.scheduler.tz
    prefix, raw = strip_prefix(ident)
    out: Dict[str, Any] = {"id": ident}
    title = ""
    with db._get_connection() as conn:
        if prefix in ("p", ""):
            sp = db.get_span(raw)
            if sp is not None:
                title = sp.title
                out["now"] = {"title": sp.title, "start": fmt_hhmm(sp.start_dt), "end": fmt_hhmm(sp.end_dt),
                              "status": sp.status.value, "time_source": sp.time_source}
            out["plan_changes"] = [
                {"at": local_iso(r["at"], tz), "change": r["change"], "tool": r["tool"], "via": r["via"],
                 "plan_date": r["plan_date"]}
                for r in _rows(conn, "SELECT at, change, tool, via, plan_date FROM plan_changes WHERE span_id = ? "
                                     "ORDER BY id DESC LIMIT 50", (raw,))]
            out["verb_changes"] = [
                {"undo_id": r["undo_id"], "at": local_iso(r["at"], tz), "change": r["change"], "because": r["because"]}
                for r in _rows(conn, "SELECT undo_id, at, change, because FROM change_items WHERE item_id = ? "
                                     "ORDER BY at DESC LIMIT 50", (f"p:{raw}",))]
        elif prefix == "l":
            info = NoteIndex(ctx).line(raw)
            title = info.text if info else ""
            out["verb_changes"] = [
                {"undo_id": r["undo_id"], "at": local_iso(r["at"], tz), "change": r["change"], "because": r["because"]}
                for r in _rows(conn, "SELECT undo_id, at, change, because FROM change_items WHERE item_id = ? "
                                     "ORDER BY at DESC LIMIT 50", (ident,))]
            out["task"] = {"completed": bool((db.get_task_history(raw) or None) and db.get_task_history(raw).completed_date)}
        if title:
            like = f"%{title}%"
            out["list_writes"] = [{"at": local_iso(r["at"], tz), "note": r["note_title"], "ok": bool(r["ok"]),
                                   "op": r["op"][:80]}
                                  for r in _rows(conn, "SELECT at, op, note_title, ok FROM joplin_writes "
                                                       "WHERE (added LIKE ? OR removed LIKE ?) "
                                                       "ORDER BY id DESC LIMIT 20",
                                                 (like, like))]
    if not (out.get("now") or out.get("plan_changes") or out.get("verb_changes") or out.get("task")):
        raise VerbError(ERR_UNKNOWN_ID, f"Nothing is recorded for {ident!r}.")
    return out


# ----------------------------------------------------------------------------
# world
# ----------------------------------------------------------------------------

def v_world(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    kind = args["kind"]
    now = now_of(ctx)
    today = today_of(ctx, now)
    day = parse_day(args.get("day"), today)
    gen = gen_of(ctx)
    out: Dict[str, Any] = {"kind": kind, "day": day.isoformat()}
    if kind == "now":
        plan = ctx.scheduler.build_day_plan(day)[0]
        out.update({"now": now.isoformat(timespec="minutes"), "weekday": now.strftime("%A"),
                    "today": today.isoformat(), "sunrise": fmt_hhmm(plan.sunrise), "sunset": fmt_hhmm(plan.sunset)})
        block = plan.block_at(now)
        if block is not None:
            out["block"] = f"{fmt_hhmm(block.start_dt)}-{fmt_hhmm(block.end_dt)}"
    elif kind == "weather":
        plan = ctx.scheduler.build_day_plan(day)[0]
        a = _assistant(ctx, plan)
        facts = a.weather_facts() if hasattr(a, "weather_facts") else []
        out["text"] = "\n".join(facts) if facts else "No forecast available right now."
    elif kind == "sky":
        from thirties_core.sky import sky_text

        out["text"] = sky_text(gen.latitude, gen.longitude, ctx.scheduler.tz, now, day)
    elif kind == "media":
        import importlib
        mod = importlib.import_module("thirties_core." + "media_picks")

        plan = ctx.scheduler.build_day_plan(day)[0]
        want = args.get("media") or "any"
        out["text"] = _call_text(mod.suggest, _assistant(ctx, plan), "" if want == "any" else want, "")
    else:
        raise bad(f"Unknown world kind {kind!r}.")
    return {"data": out}
