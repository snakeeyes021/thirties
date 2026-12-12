"""Recording verbs: `record`, `record_day`, `facts`.

They write down what happened or what is true. They never move another item: `record` changes the named item (and
its own list line and Today twin); `record_day` resizes only the Work and Sleep spans themselves; `facts` stores
facts and never touches a span's time.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.models import DayPlan, EventSpan, SpanCategory, SpanStatus, new_span_id
from thirties_core.verbs import ops
from thirties_core.verbs.envelope import (
    ERR_BAD_TIME,
    ERR_UNKNOWN_ID,
    VerbContext,
    VerbError,
    parse_day,
    parse_minutes,
    parse_time,
    strip_prefix,
)
from thirties_core.verbs.plan import (
    Facts,
    LineInfo,
    NoteIndex,
    SpanSources,
    _persist,
    bad,
    days_for_refs,
    find_span,
    is_calendar,
    is_envelope,
    note_body,
    now_of,
    prime,
    stage_op,
    stage_tick,
    today_line_for,
    today_of,
)
from thirties_core.verbs.scope import active_scope

logger = logging.getLogger(__name__)

SLACK = timedelta(minutes=5)  # a time this far past "now" is the future, not rounding
RUNNING, AUTO_DONE = "running", "auto_done"  # in_progress.py


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------

def _is_future(dt: Optional[datetime], now: datetime) -> bool:
    return dt is not None and dt > now + SLACK


def _save(ctx: VerbContext, span: EventSpan) -> None:
    """A plan item's own record. Calendar events keep their outcome apart from the calendar."""
    if is_calendar(span):
        from thirties_core.calendar_outcomes import CalendarOutcomes

        CalendarOutcomes(ctx.scheduler.state_db).record(span)
    else:
        _persist(ctx, span)


def _ended(args: Dict[str, Any], day_start: datetime, now: datetime) -> Optional[datetime]:
    """When it ended, from exactly one of `ended_at`, `at` (a clock time) or `minutes_ago`."""
    given = [k for k in ("ended_at", "at", "minutes_ago") if args.get(k) is not None and args.get(k) != ""]
    if len(given) > 1:
        raise bad(f"Give one of ended_at, at or minutes_ago, not {' and '.join(given)}.")
    if not given:
        return None
    key = given[0]
    if key == "minutes_ago":
        ago = args["minutes_ago"]
        if isinstance(ago, bool) or not isinstance(ago, int) or ago < 0:
            raise bad(f"minutes_ago expects a whole number of minutes, 0 or more, got {ago!r}.")
        return now.replace(second=0, microsecond=0) - timedelta(minutes=ago)
    return parse_time(args[key], day_start)


def _times(args: Dict[str, Any], day_start: datetime, now: datetime, planned: Optional[Tuple[datetime, datetime]],
           known_start: Optional[datetime] = None) -> Tuple[Optional[datetime], Optional[datetime], bool]:
    """(start, end, explicit_pair): parsed endpoints filled in from `minutes`, a start already recorded
    (`known_start`, from record started/still_going), or the planned duration, in that order."""
    started = parse_time(args["started_at"], day_start) if args.get("started_at") else None
    ended = _ended(args, day_start, now)
    mins = timedelta(minutes=parse_minutes(args["minutes"])) if args.get("minutes") else None
    if _is_future(started, now) or _is_future(ended, now):
        raise VerbError(ERR_BAD_TIME, "That time is still ahead; record what has happened by now.")
    said_both = bool((started and (ended or mins)) or (ended and mins))
    if started and ended is None and mins:
        ended = started + mins
    elif ended and started is None and mins:
        started = ended - mins
    if started is None and known_start is not None and (ended is None or known_start < ended):
        started = known_start  # its start is already on the record: keep it
        if ended is not None:
            said_both = True
        elif planned is not None:
            ended = max(started + timedelta(minutes=1),
                        min(started + (planned[1] - planned[0]), now.replace(second=0, microsecond=0)))
    if started and ended and ended <= started:
        raise VerbError(ERR_BAD_TIME, "ended_at must be after started_at.")
    if planned is not None:
        p_start, p_end = planned
        length = p_end - p_start
        if started and ended is None:
            ended = started + length
        elif ended and started is None:
            # ending within twice its planned length of its start: it started on time and ran long
            ran_long = p_start < ended <= p_start + 2 * length
            started = p_start if ran_long else ended - length
    return started, ended, said_both


def _capture_context(ctx: VerbContext, plan: DayPlan, span: EventSpan, now: datetime) -> None:
    """What surrounded the outcome, as it stands now (bookkeeping; never blocks the record)."""
    db = ctx.scheduler.state_db
    try:
        from thirties_core.day_times import night_sleep, wake_time
        from thirties_core.outcome_context import OutcomeContextStore

        history = db.get_spans_between(plan.day_start - timedelta(hours=18), plan.day_start)
        bed = night_sleep(plan, history)
        OutcomeContextStore(db).record(plan, span, now, wake_time(plan, history), bed.start_dt if bed else None)
    except Exception as e:
        logger.debug("outcome context skipped: %s", e)


def _tick_lines(ctx: VerbContext, index: NoteIndex, span: Optional[EventSpan], home: Optional[LineInfo],
                title: str, notes: List[str], *, ticked: bool = True) -> None:
    """Toggle only the home checkbox and Today twin; other list lines stay untouched."""
    from thirties_core.today import TodayLinks

    today_note = index.role_note("today")
    today_id = str(today_note["id"]) if today_note else ""
    links = TodayLinks(ctx.scheduler.state_db)
    ticks: List[Tuple[str, str]] = []  # (note id, line text)
    if home is not None and home.role != "routine":
        if (home.done) != ticked:
            ticks.append((home.note_id, home.text))
        if home.note_id == today_id:
            link = links.home_of(home.text)
            twin = index.line(link["home_id"]) if link else None
            if twin is not None and twin.done != ticked and twin.role != "routine":
                ticks.append((twin.note_id, twin.text))
        elif today_id:
            linked = links.today_title_of(home.id)
            if linked:
                t = _find_today_text(ctx, today_id, linked, open_state=ticked)
                if t:
                    ticks.append((today_id, t))
    if not ticks and today_id:  # not on any list: its Today copy, if the plan put one there
        t = None
        if span is not None:
            t = today_line_for(ctx, span, index) if ticked else _find_today_text(ctx, today_id, span.title, open_state=False)
        elif title:
            t = _find_today_text(ctx, today_id, title, open_state=ticked)
        if t:
            ticks.append((today_id, t))
    if home is None and span is not None and span.task_id:
        if not ticks:
            notes.append("Home checkbox missing; list unchanged.")
    for nid, text in ticks:
        if not stage_tick(ctx, nid, text, because="own_line", ticked=ticked):
            if not _joplin_on():
                notes.append("Joplin writeback disabled in Preferences; checkboxes unchanged.")
                return


def _joplin_on() -> bool:
    scope = active_scope()
    st = scope.staging_writer if scope is not None else None
    return bool(st is not None and st.allowed)


def _find_today_text(ctx: VerbContext, today_id: str, wanted: str, *, open_state: bool) -> Optional[str]:
    """The text of the Today line worded `wanted` (open lines when `open_state`, ticked ones otherwise)."""
    from thirties_core.joplin_engine import CHECKBOX_REGEX, DONE_CHECKBOX_REGEX

    _, body = note_body(ctx, today_id)
    rx = CHECKBOX_REGEX if open_state else DONE_CHECKBOX_REGEX
    want = wanted.strip().lower()
    for line in body.splitlines():
        m = rx.match(line)
        if m and m.group(2).strip().lower() == want:
            return m.group(2).strip()
    return None


SKIPPED_MARK = " - skipped"  # a skipped step under a parent on Today: ticked, with this after its words
SUPERSEDE_DAYS = 7  # how far back earlier open copies of a finished item are closed


def _box(line: str) -> Optional[Tuple[int, bool, str]]:
    """(indent width, ticked, words) of a checklist line, else None."""
    from thirties_core.joplin_engine import CHECKBOX_REGEX, DONE_CHECKBOX_REGEX

    m = CHECKBOX_REGEX.match(line)
    done = False
    if not m:
        m = DONE_CHECKBOX_REGEX.match(line)
        done = bool(m)
    if not m:
        return None
    return len(m.group(1).replace("\t", "    ")), done, m.group(2).strip()


def _parent_index(lines: List[str], i: int) -> Optional[int]:
    """The checklist line that line `i` is nested under, if any."""
    me = _box(lines[i])
    if me is None or me[0] == 0:
        return None
    for k in range(i - 1, -1, -1):
        b = _box(lines[k])
        if b is not None and b[0] < me[0]:
            return k
        if b is None and lines[k].strip():
            return None
    return None


def _children(lines: List[str], p: int) -> List[Tuple[int, bool, str]]:
    """The checklist lines nested under line `p` (today.group_items, with their line numbers and state)."""
    top = _box(lines[p])
    out: List[Tuple[int, bool, str]] = []
    for k in range(p + 1, len(lines)):
        b = _box(lines[k])
        if b is not None and top is not None and b[0] > top[0]:
            out.append((k, b[1], b[2]))
        elif b is not None or lines[k].strip():
            break
    return out


def _today_child(ctx: VerbContext, index: NoteIndex, span: EventSpan) -> Optional[Tuple[str, int, int, str]]:
    """(Today note id, line number, parent line number, parent line) for this item's open Today line when it is
    nested under a parent line; None when it isn't on Today or sits at the top level."""
    note = index.role_note("today")
    text = today_line_for(ctx, span, index) if note is not None else None
    if text is None:
        return None
    nid = str(note["id"])
    lines = note_body(ctx, nid)[1].split("\n")
    for i, line in enumerate(lines):
        b = _box(line)
        if b is not None and not b[1] and b[2].lower() == text.strip().lower():
            p = _parent_index(lines, i)
            return (nid, i, p, lines[p]) if p is not None else None
    return None


def _agent_line_op(nid: str, lines: List[str], i: int, verb: str, **fields: Any) -> Dict[str, Any]:
    op: Dict[str, Any] = {"op": "agent_edit", "verb": verb, "note_id": nid, "title": "", "line_index": i,
                          "line": i + 1, "_expect": lines[i]}
    op.update(fields)
    return op


def _mark_skipped_child(ctx: VerbContext, child: Tuple[str, int, int, str], notes: List[str]) -> None:
    """A skipped step under a parent on Today is ticked with "- skipped" after it, so it never sits there open."""
    nid, i, _p, _pl = child
    lines = note_body(ctx, nid)[1].split("\n")
    b = _box(lines[i]) if i < len(lines) else None
    if b is None or b[1]:
        return
    indent = lines[i][:len(lines[i]) - len(lines[i].lstrip())]
    if stage_op(ctx, _agent_line_op(nid, lines, i, "edit_line", text=f"{indent}- [x] {b[2]}{SKIPPED_MARK}"),
                because="own_line"):
        notes.append("Its Today line is marked skipped.")


def _unmark_skipped_child(ctx: VerbContext, index: NoteIndex, span: EventSpan) -> bool:
    """`open` on a skipped step: its "- skipped" Today line is opened again, and so is its parent if ticked."""
    note = index.role_note("today")
    if note is None:
        return False
    nid = str(note["id"])
    lines = note_body(ctx, nid)[1].split("\n")
    want = (span.title.strip() + SKIPPED_MARK).lower()
    for i, line in enumerate(lines):
        b = _box(line)
        if b is not None and b[1] and b[2].lower() == want:
            indent = line[:len(line) - len(line.lstrip())]
            stage_op(ctx, _agent_line_op(nid, lines, i, "edit_line", text=f"{indent}- [ ] {span.title.strip()}"),
                     because="own_line")
            _reopen_parent(ctx, nid, i)
            return True
    return False


def _reopen_parent(ctx: VerbContext, nid: str, i: int) -> None:
    lines = note_body(ctx, nid)[1].split("\n")
    p = _parent_index(lines, i) if i < len(lines) else None
    if p is not None and (_box(lines[p]) or (0, False, ""))[1]:
        stage_op(ctx, _agent_line_op(nid, lines, p, "untick_line"), because="own_line")


def _close_parent(ctx: VerbContext, child: Optional[Tuple[str, int, int, str]], notes: List[str]) -> None:
    """Every line under the Today parent now done or skipped, at least one done: tick the parent too."""
    if child is None:
        return
    nid, _i, p, parent_line = child
    lines = note_body(ctx, nid)[1].split("\n")
    if p >= len(lines) or lines[p] != parent_line:
        return
    top = _box(lines[p])
    kids = _children(lines, p)
    if top is None or top[1] or not kids or not all(done for _, done, _ in kids):
        return
    if not any(not text.lower().endswith(SKIPPED_MARK.strip().lower()) for _, _, text in kids):
        return
    if stage_op(ctx, _agent_line_op(nid, lines, p, "tick_line"), because="own_line"):
        notes.append(f"Everything under {top[2]} on Today is done or skipped; it is ticked too.")


def _tick_today_copy(ctx: VerbContext, index: NoteIndex, span: EventSpan, home: Optional[LineInfo],
                     notes: List[str], *, allow_today_home: bool = False) -> None:
    """Tick only the item's Today copy, never an external source line. When the item lives only on Today,
    leave it open for an explicit session (`allow_today_home=False`)."""
    note = index.role_note("today")
    if note is None:
        return
    nid = str(note["id"])
    if not allow_today_home and home is not None and home.note_id == nid:
        return
    text = today_line_for(ctx, span, index)
    if text and not stage_tick(ctx, nid, text, because="own_line", ticked=True) and not _joplin_on():
        notes.append("Joplin writeback disabled in Preferences; checkboxes unchanged.")


def _tick_sources(ctx: VerbContext, index: NoteIndex, span: EventSpan, refs: List[str], notes: List[str]) -> None:
    """Tick each list line the block stands for (only lines named in `source`; a whole note is never ticked)."""
    db = ctx.scheduler.state_db
    for ref in refs:
        if ref.startswith("n:"):
            notes.append("A whole note is never ticked; its lines stay as they are.")
            continue
        info = index.line(ref[2:])
        if info is None:
            notes.append(f"{ref} isn't on its list any more; nothing ticked for it.")
            continue
        if info.role == "routine" or info.done:
            continue
        try:
            db.record_task_completed(info.id, span_day_of(ctx, span))
        except Exception as e:
            logger.debug("task history skipped: %s", e)
        if not stage_tick(ctx, info.note_id, info.text, because="own_line", ticked=True) and not _joplin_on():
            notes.append("Joplin writeback disabled in Preferences; checkboxes unchanged.")
            return


def span_day_of(ctx: VerbContext, span: EventSpan) -> date:
    from thirties_core.verbs.plan import span_day

    return span_day(ctx, span)


def _supersede_earlier(ctx: VerbContext, span: EventSpan, notes: List[str]) -> None:
    """A direct item done: its earlier copies still open or skipped in the days before are closed (status unknown,
    with a note saying when it was done), so they never come back as leftovers."""
    if not span.task_id:
        return
    db = ctx.scheduler.state_db
    lo = span.start_dt - timedelta(days=SUPERSEDE_DAYS)
    closed = []
    for s in db.get_spans_between(lo, span.start_dt):
        if (s.id == span.id or s.task_id != span.task_id or is_calendar(s) or s.start_dt >= span.start_dt
                or s.status not in (SpanStatus.PLANNED, SpanStatus.SKIPPED)
                or s.time_source in (RUNNING, AUTO_DONE)):
            continue
        s.status = SpanStatus.UNKNOWN
        s.notes = (s.notes + "; " if s.notes else "") + f"done on {span_day_of(ctx, span).isoformat()}"
        _persist(ctx, s)
        closed.append(s)
    if closed:
        notes.append(f"Closed {len(closed)} earlier open cop{'y' if len(closed) == 1 else 'ies'} of {span.title}.")


# ----------------------------------------------------------------------------
# record
# ----------------------------------------------------------------------------

def v_record(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    status = args["status"]
    now = now_of(ctx)
    today = today_of(ctx, now)
    plans = prime(ctx, *days_for_refs(ctx, [args["item"]], today))
    fx = Facts(ctx)
    index = NoteIndex(ctx)
    db = ctx.scheduler.state_db
    notes: List[str] = []
    ref = str(args["item"])
    prefix, raw = strip_prefix(ref)

    span: Optional[EventSpan] = None
    plan: DayPlan = plans[today]
    try:
        span, plan = find_span(ctx, ref, plans)
    except VerbError as e:
        if not (prefix == "l" and index.line(raw) is not None and e.code == ERR_UNKNOWN_ID):
            raise
    home: Optional[LineInfo] = index.line(span.task_id) if (span is not None and span.task_id) else (
        index.line(raw) if prefix == "l" else None)
    title = span.title if span is not None else (home.text if home else ref)
    if span is not None and is_envelope(span):
        raise bad(f"{span.title} is Work/Sleep; record_day records its actual times.")
    someone_else = args.get("by") == "someone_else"
    note_text = (args.get("note") or "").strip()
    day = plan.target_date

    if span is None:
        return _record_line_only(args, ctx, plan, home, index, fx, now, notes, someone_else)

    planned_window = (span.start_dt, span.end_dt)
    stored = SpanSources(db).get(span.id) or {"refs": [], "relation": ""}
    relation = args.get("relation") or stored["relation"]
    refs = stored["refs"]
    spread = any(r.startswith("n:") for r in refs) or sum(r.startswith("l:") for r in refs) > 1
    tick_source = args.get("tick_source")

    if status in ("done", "partial"):
        started, ended, said_both = _times(args, plan.day_start, now, planned_window if not is_calendar(span) else None,
                                           known_start=span.actual_start)
        if is_calendar(span):
            length = span.end_dt - span.start_dt
            if started and not ended:
                ended = started + length
            if ended and not started:
                started = ended - length
        span.status = SpanStatus.DONE if status == "done" else SpanStatus.PARTIAL
        if note_text or someone_else:
            span.notes = note_text or "done by someone else"
        span.actual_start = started or span.start_dt
        span.actual_end = ended or span.end_dt
        if (span.actual_start, span.actual_end) != (span.start_dt, span.end_dt) and not is_calendar(span):
            if span.planned_start is None:
                span.planned_start, span.planned_end = span.start_dt, span.end_dt
            span.start_dt, span.end_dt = span.actual_start, span.actual_end  # it sits where it really happened
        if someone_else:
            span.time_source = "estimated"
        elif said_both:
            span.time_source = "reported"
        elif started or ended:
            span.time_source = "estimated"
        else:
            span.time_source = "planned"
        _save(ctx, span)
        _capture_context(ctx, plan, span, now)
        for_good = bool(args.get("for_good"))
        child = _today_child(ctx, index, span) if status == "done" else None
        today_note = index.role_note("today")
        today_nid = str(today_note["id"]) if today_note is not None else ""
        finish_source = (tick_source is True) or (tick_source is None and (for_good or relation == "direct"))
        if status == "partial":
            notes.append("A session on it: its list line stays open.")
        elif not finish_source:
            # Safe default: tick only the Today copy; never guess from list roles whether to tick an external source.
            today_only = home is not None and home.note_id == today_nid and not spread
            explicit_session = relation == "session" or tick_source is False
            _tick_today_copy(ctx, index, span, home, notes, allow_today_home=(today_only and not explicit_session))
            has_external_source = spread or (home is not None and home.role != "routine" and home.note_id != today_nid)
            if explicit_session:
                notes.append("A session on it: its source stays open.")
            elif has_external_source:
                notes.append("Source line stays open by default; pass relation='direct' or tick_source=true to finish it.")
        else:
            if spread:
                _tick_sources(ctx, index, span, refs, notes)
                _tick_today_copy(ctx, index, span, home, notes)
            else:
                if span.task_id:
                    try:
                        db.record_task_completed(span.task_id, day)
                    except Exception as e:
                        logger.debug("task history skipped: %s", e)
                _tick_lines(ctx, index, span, home, title, notes, ticked=True)
            if relation == "direct":
                _supersede_earlier(ctx, span, notes)
        _close_parent(ctx, child, notes)
        return {"notes": notes}

    if status == "skipped":
        child = _today_child(ctx, index, span)
        span.status = SpanStatus.SKIPPED
        span.actual_start = span.actual_end = None
        if is_calendar(span):
            span.time_source = ""
        if note_text:
            span.notes = note_text
        _save(ctx, span)
        if child is not None:  # a step under a parent on Today
            _mark_skipped_child(ctx, child, notes)
            _close_parent(ctx, child, notes)
        elif today_line_for(ctx, span, index) is not None:
            notes.append("Today checkbox kept.")
        return {"notes": notes}

    if status == "unknown":
        span.status = SpanStatus.UNKNOWN
        if note_text:
            span.notes = note_text
        _save(ctx, span)
        return {"notes": notes}

    if status in ("started", "still_going"):
        if span.status != SpanStatus.PLANNED:
            raise bad(f"{span.title} is already marked {span.status.value}; record 'open' first to change that.")
        if is_calendar(span) or span.category not in (SpanCategory.ACTIVITY, SpanCategory.TASK):
            raise bad(f"{span.title} isn't something to mark as in progress.")
        began = parse_time(args["started_at"], plan.day_start) if args.get("started_at") else None
        if _is_future(began, now):
            raise VerbError(ERR_BAD_TIME, "That time is still ahead; record what has happened by now.")
        expected = parse_time(args["expected_end"], plan.day_start) if args.get("expected_end") else None
        if span.planned_start is None:
            span.planned_start, span.planned_end = span.start_dt, span.end_dt
        if status == "started":
            span.actual_start = began or now.replace(second=0, microsecond=0)
        elif span.actual_start is None:
            span.actual_start = began or span.start_dt
        elif began is not None:
            span.actual_start = began
        span.time_source = AUTO_DONE if span.time_source == AUTO_DONE else RUNNING
        span.last_going = now
        if expected is not None:
            span.expected_end = expected
        if note_text:
            span.notes = note_text
        _save(ctx, span)
        return {"notes": notes}

    if status == "open":
        if span.status == SpanStatus.PLANNED and span.actual_start is None:
            notes.append(f"{span.title}: still open.")
            return {"notes": notes}
        was_skipped = span.status == SpanStatus.SKIPPED
        span.status = SpanStatus.PLANNED
        span.actual_start = span.actual_end = None
        span.last_going = span.expected_end = None
        span.time_source = ""
        if span.planned_start is not None and not is_calendar(span):
            span.start_dt, span.end_dt = span.planned_start, span.planned_end or span.end_dt
        span.planned_start = span.planned_end = None
        _save(ctx, span)
        if span.task_id:
            try:
                from thirties_core.done_log import clear_completed

                clear_completed(db, span.task_id)
            except Exception as e:
                logger.debug("done record not cleared: %s", e)
        if not (was_skipped and _unmark_skipped_child(ctx, index, span)):
            _tick_lines(ctx, index, span, home, title, notes, ticked=False)
            _reopen_today_parent(ctx, index, span)
        _unfile_if_filed(ctx, title, notes)
        return {"notes": notes}

    raise bad(f"Unknown status {status!r}.")


def _reopen_today_parent(ctx: VerbContext, index: NoteIndex, span: EventSpan) -> None:
    """A step opened again under a ticked parent on Today opens the parent too."""
    note = index.role_note("today")
    if note is None:
        return
    nid = str(note["id"])
    text = today_line_for(ctx, span, index)
    if text is None:
        return
    lines = note_body(ctx, nid)[1].split("\n")
    for i, line in enumerate(lines):
        b = _box(line)
        if b is not None and not b[1] and b[2].lower() == text.strip().lower():
            _reopen_parent(ctx, nid, i)
            return


def _unfile_if_filed(ctx: VerbContext, title: str, notes: List[str]) -> None:
    """A done line that was already filed in the Done note is put back on its list."""
    from thirties_core.verbs.plan import stage_op

    try:
        from thirties_core.done_log import DoneLog

        rec = DoneLog(ctx.scheduler.state_db).latest(title)
    except Exception:
        rec = None
    if not rec or rec.get("state") not in (None, "", "filed"):
        return
    try:
        if stage_op(ctx, {"op": "unfile_done", "key": rec["key"], "title": rec["title"],
                          "note_id": rec["source_note_id"]}, because="own_line"):
            notes.append("Its line had been filed in the Done note; it is put back on its list.")
    except VerbError:
        notes.append("Its line had been filed in the Done note and could not be put back.")


def _record_line_only(args: Dict[str, Any], ctx: VerbContext, plan: DayPlan, home: Optional[LineInfo],
                      index: NoteIndex, fx: Facts, now: datetime, notes: List[str], someone_else: bool
                      ) -> Dict[str, Any]:
    """An `l:` item with no plan item: record against the task (task_history) and tick its line."""
    status = args["status"]
    db = ctx.scheduler.state_db
    if home is None:
        raise VerbError(ERR_UNKNOWN_ID, f"No plan item or list line {args['item']!r}.")
    if status in ("started", "still_going", "unknown"):
        raise bad(f"{home.ref} isn't on the plan: place it first, then record {status}.")
    if status == "skipped":
        notes.append(f"{home.text} isn't on the plan; there is nothing to skip.")
        return {"notes": notes}
    if status == "open":
        try:
            from thirties_core.done_log import clear_completed

            clear_completed(db, home.id)
        except Exception:
            pass
        _tick_lines(ctx, index, None, home, home.text, notes, ticked=False)
        _unfile_if_filed(ctx, home.text, notes)
        return {"notes": notes}
    started, ended, said_both = _times(args, plan.day_start, now, None)
    if started or ended:  # the time it took goes on the record as its own logged item
        usual = fx.store.get(home.text)
        length = timedelta(minutes=(usual.minutes if usual is not None and usual.minutes else 30))
        ended = ended or (started + length)
        started = started or (ended - length)
        logged = EventSpan(new_span_id(), home.text, started, ended, SpanCategory.TASK, task_id=home.id,
                           status=SpanStatus.DONE if status == "done" else SpanStatus.PARTIAL,
                           actual_start=started, actual_end=ended, notes=(args.get("note") or "").strip(),
                           time_source="estimated" if someone_else or not said_both else "reported")
        plan.spans.append(logged)
        _persist(ctx, logged)
    tick_source, relation = args.get("tick_source"), args.get("relation") or ""
    for_good = bool(args.get("for_good"))
    explicit_session = status == "partial" or tick_source is False or relation == "session"
    finish_source = (tick_source is True) or (tick_source is None and (for_good or relation == "direct"))
    if explicit_session:
        notes.append("A session on it: its list line stays open.")
        return {"notes": notes}
    if not finish_source and home.role != "today":
        notes.append("Source line stays open by default; pass relation='direct' or tick_source=true to finish it.")
        return {"notes": notes}
    try:
        db.record_task_completed(home.id, plan.target_date)
    except Exception as e:
        logger.debug("task history skipped: %s", e)
    _tick_lines(ctx, index, None, home, home.text, notes, ticked=True)
    return {"notes": notes}


# ----------------------------------------------------------------------------
# record_day
# ----------------------------------------------------------------------------

def v_record_day(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    from thirties_core.day_times import DayTimesError, record_day_times
    from thirties_core.memory import EnergyLog

    now = now_of(ctx)
    today = today_of(ctx, now)
    day = parse_day(args.get("day"), today)
    plan = prime(ctx, day)[day]
    db = ctx.scheduler.state_db
    notes: List[str] = []
    times = {k: args.get(k) for k in ("woke", "slept", "work_started", "work_ended") if args.get(k)}
    energy = args.get("energy")
    if not times and energy is None:
        raise bad("Provide woke, slept, work_started, work_ended, or energy.")
    if energy is None and args.get("energy_note"):
        raise bad("energy_note needs energy.")
    if times:
        clean = {k: parse_time(v, plan.day_start).time() for k, v in times.items()}
        history = db.get_spans_between(plan.day_start - timedelta(hours=18), plan.day_end)
        try:
            changed, _said = record_day_times(plan, now, source="reported", history=history, **clean)
        except DayTimesError as e:
            raise bad(str(e))
        for span in changed:  # only the Work and Sleep spans themselves
            _persist(ctx, span)
            if plan.get_span(span.id) is None and span.overlaps(plan.day_start, plan.day_end):
                plan.spans.append(span)
    if energy is not None:
        EnergyLog(db).record(int(energy), at=now, note=(args.get("energy_note") or ""))
        notes.append(f"Energy {max(1, min(5, int(energy)))}/5 noted.")
    return {"notes": notes}


# ----------------------------------------------------------------------------
# facts
# ----------------------------------------------------------------------------

SPAN_LEVEL = ("after", "before", "not_before", "done_by", "daylight", "exact_time")
ALWAYS_LASTING = ("minutes", "goes_with", "exclusive", "travel", "time_set_by", "relies_on")
LINE_LEVEL = ("urgency", "due", "horizon", "estimate")
CLEARABLE = SPAN_LEVEL + ALWAYS_LASTING + ("fixed_at", "shares_with") + LINE_LEVEL + ("note",)


def _name_of(ctx: VerbContext, ref: str, plans: Dict[date, DayPlan], index: NoteIndex) -> str:
    """A fact's other item, as a name (a plan item's title, a list line's text, or the text as given)."""
    prefix, raw = strip_prefix(str(ref))
    if prefix == "l":
        info = index.line(raw)
        if info is not None:
            return info.text
    if prefix == "p":
        try:
            return find_span(ctx, ref, plans)[0].title
        except VerbError:
            pass
    return str(ref).strip()


def _span_ids(ctx: VerbContext, refs: List[str], plans: Dict[date, DayPlan], own: Optional[EventSpan]) -> List[str]:
    out: List[str] = []
    for ref in refs:
        sp, _ = find_span(ctx, ref, plans)
        if own is not None and sp.id == own.id:
            raise bad("An item can't be tied to itself.")
        out.append(sp.id)
    return out


def v_facts(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    from thirties_core.item_facts import Lasting, item_name
    from thirties_core.lists import ListCatalog
    from thirties_core.sharing import SharingRules

    to_set: Dict[str, Any] = dict(args.get("set") or {})
    to_clear: List[str] = [c for c in (args.get("clear") or [])]
    if not to_set and not to_clear:
        raise bad("Give set or clear.")
    unknown = [c for c in to_clear if c not in CLEARABLE]
    if unknown:
        raise bad(f"Can't clear {', '.join(unknown)}; clearable facts: {', '.join(CLEARABLE)}.")
    lasting_flag = bool(args.get("lasting"))
    now = now_of(ctx)
    today = today_of(ctx, now)
    refs = [str(args["item"])] + [str(r) for k in ("after", "before", "goes_with") for r in (to_set.get(k) or [])]
    plans = prime(ctx, *days_for_refs(ctx, refs, today))
    fx = Facts(ctx)
    index = NoteIndex(ctx)
    db = ctx.scheduler.state_db
    notes: List[str] = []
    ref = str(args["item"])
    prefix, raw = strip_prefix(ref)

    span: Optional[EventSpan] = None
    plan: DayPlan = plans[today]
    try:
        span, plan = find_span(ctx, ref, plans)
    except VerbError as e:
        if not (prefix == "l" and index.line(raw) is not None):
            raise
    home = index.line(span.task_id) if (span is not None and span.task_id) else (index.line(raw) if prefix == "l" else None)
    title = span.title if span is not None else (home.text if home else ref)
    day = plan.target_date

    lasting_row = fx.store.get(title) or Lasting(name=item_name(title), title=title)
    lasting_changed = False
    sf = fx.span(span.id) if span is not None else None
    sf_changed = False

    def need_line(what: str) -> LineInfo:
        if home is None:
            raise bad(f"{what} applies to a list line: give its l:... id, or a plan item linked to one.")
        return home

    def hhmm(value: str, ds: datetime) -> Tuple[datetime, str]:
        dt = parse_time(value, ds)
        return dt, dt.strftime("%H:%M")

    day_start = plan.day_start

    # --- set ---
    if "minutes" in to_set:
        lasting_row.minutes = parse_minutes(to_set["minutes"])
        lasting_changed = True
        notes.append("minutes is stored as its usual length (every day); this plan item was not resized.")
    if "fixed_at" in to_set:
        dt, text = hhmm(to_set["fixed_at"], day_start)
        if lasting_flag or span is None:
            lasting_row.fixed_at = text
            lasting_changed = True
        else:
            sf.anchored = True
            sf_changed = True
            notes.append("fixed_at applies to this date only; span marked anchored.")
    for key in ("not_before",):
        if key in to_set:
            dt, text = hhmm(to_set[key], day_start)
            if lasting_flag:
                lasting_row.not_before = text
                lasting_changed = True
            elif span is not None:
                sf.not_before = dt
                sf_changed = True
            else:
                from thirties_core import constraints

                constraints.record(db, day, title, not_before=text)
    if "done_by" in to_set:
        dt, text = hhmm(to_set["done_by"], day_start)
        if span is not None:
            sf.done_by = dt
            sf_changed = True
            if lasting_flag:
                notes.append("done_by holds for this day only; no lasting form exists.")
        else:
            from thirties_core import constraints

            constraints.record(db, day, title, done_by=text)
    if "daylight" in to_set:
        if lasting_flag or span is None:
            lasting_row.daylight = bool(to_set["daylight"])
            lasting_changed = True
        else:
            sf.daylight = bool(to_set["daylight"])
            sf_changed = True
    if "exact_time" in to_set:
        if span is None:
            raise bad("exact_time applies to a planned item: give its p:... id or place it first.")
        sf.exact_time = bool(to_set["exact_time"])
        sf_changed = True
        if lasting_flag:
            notes.append("exact_time holds for this planned item only; no lasting form exists.")
    for key in ("after", "before"):
        if key in to_set:
            refs_k = list(to_set[key] or [])
            if key == "after" and lasting_flag:
                lasting_row.after = sorted(set(lasting_row.after) | {_name_of(ctx, r, plans, index) for r in refs_k})
                lasting_changed = True
            elif span is not None:
                ids = _span_ids(ctx, refs_k, plans, span)
                setattr(sf, key, sorted(set(getattr(sf, key)) | set(ids)))
                sf_changed = True
                if lasting_flag:
                    notes.append(f"{key} holds for this day only; no lasting form exists.")
            else:
                from thirties_core import constraints

                names = [_name_of(ctx, r, plans, index) for r in refs_k]
                constraints.record(db, day, title, **{key: names})
    if "goes_with" in to_set:
        lasting_row.goes_with = sorted(set(lasting_row.goes_with)
                                       | {_name_of(ctx, r, plans, index) for r in (to_set["goes_with"] or [])})
        lasting_changed = True
    if "exclusive" in to_set:
        lasting_row.exclusive = bool(to_set["exclusive"])
        lasting_changed = True
    if "travel" in to_set:
        lasting_row.travel = parse_minutes((to_set["travel"] or {}).get("minutes") or 0) if (to_set["travel"] or {}).get("minutes") else 0
        lasting_changed = True
    for key in ("time_set_by", "relies_on"):
        if key in to_set:
            setattr(lasting_row, key, str(to_set[key] or "").strip())
            lasting_changed = True
    if "shares_with" in to_set:
        rules = SharingRules(db)
        for entry in to_set["shares_with"] or []:
            other = str(entry.get("with") or "").strip()
            together = bool(entry.get("together", True))
            if not other:
                raise bad("shares_with needs 'with'.")
            if lasting_flag or span is None:
                try:
                    rules.set(title, other, together)
                except ValueError as e:
                    raise bad(str(e))
            elif together:
                sp2, _ = find_span(ctx, other, plans)
                ops.record_day_share(db, day, span.id, sp2.id)
            else:
                raise bad("A day-only 'can't share' isn't stored; set lasting=true to store that rule.")
    if "urgency" in to_set or "due" in to_set:
        line = need_line("urgency/due")
        catalog = ListCatalog(db)
        existing = catalog.urgencies().get(line.id)
        urgency = to_set.get("urgency") or (existing or {}).get("urgency")
        if not urgency:
            raise bad("due needs an urgency (set urgency too, or give the line one first).")
        due = parse_day(to_set["due"], today) if to_set.get("due") else (
            date.fromisoformat(existing["due"]) if existing and existing.get("due") and "due" not in to_set else None)
        catalog.set_urgency(line.id, urgency, due, note_id=line.note_id, title=line.text, source="user")
    if "horizon" in to_set:
        line = need_line("horizon")
        from thirties_core.horizons import HorizonCatalog

        HorizonCatalog(db).set_item(line.id, to_set["horizon"], note_id=line.note_id, title=line.text, source="user")
    if "estimate" in to_set:
        line = need_line("estimate")
        from thirties_core.efforts import parse_estimate
        from thirties_core.project_facts import ProjectFacts

        est = to_set["estimate"] or {}
        try:
            rec = parse_estimate(db, f"{est.get('amount')} {est.get('unit') or ''}".strip())
        except ValueError as e:
            raise bad(str(e))
        rec["title"] = line.text
        ProjectFacts(db).set("estimate", line.id, rec)
    if "note" in to_set:
        from thirties_core.titles import ItemNotes

        ItemNotes(db).set(str(to_set["note"] or ""), home.id if home else "", title)
    if span is None and any(k in to_set for k in ("after", "before", "not_before", "done_by")) and not lasting_flag:
        notes.append("Not scheduled yet; stored by title for that date until placed.")

    # --- clear ---
    for key in to_clear:
        if key in ("after", "before", "not_before", "done_by", "daylight", "exact_time"):
            if span is not None:
                if key in ("after", "before"):
                    setattr(sf, key, [])
                elif key in ("daylight", "exact_time"):
                    setattr(sf, key, False)
                else:
                    setattr(sf, key, None)
                sf_changed = True
            if key == "after":
                lasting_row.after, lasting_changed = [], True
            elif key == "not_before":
                lasting_row.not_before, lasting_changed = "", True
            elif key == "daylight":
                lasting_row.daylight, lasting_changed = False, True
        elif key == "fixed_at":
            lasting_row.fixed_at, lasting_changed = "", True
            if span is not None:
                sf.anchored, sf_changed = False, True
        elif key == "minutes":
            lasting_row.minutes, lasting_changed = 0, True
        elif key == "goes_with":
            lasting_row.goes_with, lasting_changed = [], True
        elif key == "exclusive":
            lasting_row.exclusive, lasting_changed = False, True
        elif key == "travel":
            lasting_row.travel, lasting_changed = 0, True
        elif key in ("time_set_by", "relies_on"):
            setattr(lasting_row, key, "")
            lasting_changed = True
        elif key == "shares_with":
            from thirties_core.sharing import kind_of

            k = kind_of(title)
            with db._get_connection() as conn:
                conn.execute("DELETE FROM sharing_rules WHERE ? IN (first, second)", (k,))
        elif key in ("urgency", "due"):
            line = need_line(key)
            cat = ListCatalog(db)
            row = cat.urgencies().get(line.id)
            if row is not None:
                if key == "urgency":
                    with db._get_connection() as conn:
                        conn.execute("DELETE FROM item_urgency WHERE item_id = ?", (line.id,))
                else:
                    cat.set_urgency(line.id, row["urgency"], None, note_id=row.get("note_id", ""),
                                    title=row.get("title", ""), source="user")
        elif key == "horizon":
            line = need_line("horizon")
            with db._get_connection() as conn:
                conn.execute("DELETE FROM horizon_marks WHERE ref = ?", (f"item:{line.id}",))
        elif key == "estimate":
            line = need_line("estimate")
            from thirties_core.project_facts import ProjectFacts

            ProjectFacts(db).delete("estimate", line.id)
        elif key == "note":
            from thirties_core.titles import ItemNotes

            ItemNotes(db).set("", home.id if home else "", title)

    if lasting_changed:
        fx.store.set(lasting_row)
    if sf_changed and span is not None:
        fx.spans.set(span.id, sf)
    return {"notes": notes}
