"""The compact context builder for the cloud brains.

``build(tools, now, user_message="", messages=None) -> (system_text, messages)``

The system text is laid out stable first (so a provider's prefix cache can hold it), each part under a ``## HEADER``
line, and a part with nothing in it is left out:

    assistant.md · THEIR RULES · THEIR WAYS · NOW · SINCE YOUR LAST TURN · THE DAY · AHEAD · RELEVANT LISTS ·
    RECENT CORRECTIONS

Everything is read inside a rollback scope (``verbs.scope.VerbScope`` in read mode), so building context can never
write: whatever a read helper touches along the way (a day plan's own set-up, a schema check) is rolled back.

The context states facts and marks only. It never says what to do about them: that is the assistant's judgement
(docs/THE_LINE.md). Tokens are estimated as characters ÷ 4; over 20k tokens, parts are trimmed in a fixed order:
older talk, relevant lists, ahead, memory notes, the day's earlier part.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

PROMPT_PATH = Path(__file__).parent / "prompts" / "assistant.md"
TOKEN_BUDGET = 20_000
CONTEXT_PREFIX = "[Context, not from the user] "  # a note placed among the chat turns: never shown, never the user's
HEX16 = re.compile(r"^[0-9a-f]{16}$")

# character caps per part (tokens x 4)
RULES_CAP = 4_000
WAYS_CAP = 8_000
NOW_CAP = 1_200
SINCE_CAP = 1_200
DAY_CAP = 12_000
AHEAD_CAP = 4_000
LISTS_CAP = 6_000
CORRECTIONS_CAP = 4_000
TALK_CAP = 16_000  # today's conversation

RULES_SECTION = "Approved rules"
LEARNED_SECTION = "What I've learned"
PROFILE_SECTIONS = ("Habits & routines", "Preferences", "Near-term goals", "Long-term goals", "Observations")
MAX_LEARNED_LINES = 15
MAX_LIST_LINES = 25
EARLIER_DAYS = 3

# the order parts are trimmed in, and how many steps each one has
TRIM_ORDER = (("talk", 3), ("lists", 3), ("ahead", 3), ("memory", 3), ("earlier", 1))


def est_tokens(text: str) -> int:
    return len(text or "") // 4


def _cap(text: str, chars: int) -> str:
    return text if len(text) <= chars else text[:chars].rsplit("\n", 1)[0]


def _safe(default: Any, fn: Callable[[], Any], what: str) -> Any:
    """A part that can't be read is left out; it never costs the user their turn."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        logger.debug("Context: couldn't read %s: %s", what, e)
        return default


_prompt_cache: Dict[str, str] = {}


def load_prompt() -> str:
    """The principles prompt, verbatim."""
    if "text" not in _prompt_cache:
        _prompt_cache["text"] = PROMPT_PATH.read_text(encoding="utf-8").strip()
    return _prompt_cache["text"]


# ----------------------------------------------------------------------------------------------------------------
# small formatting helpers
# ----------------------------------------------------------------------------------------------------------------

def hhmm(dt: Optional[datetime]) -> str:
    return dt.strftime("%H:%M") if dt is not None else ""


def _iso_hhmm(value: Any, tz: Any = None) -> str:
    """The clock time of an ISO timestamp stored in a log row ('' when it can't be read)."""
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return ""
    return (dt.astimezone(tz) if tz is not None and dt.tzinfo else dt).strftime("%H:%M")


def _minutes(td: timedelta) -> str:
    m = int(td.total_seconds() // 60)
    h, mm = divmod(m, 60)
    return f"{h}h{mm:02d}m" if h else f"{mm}m"


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


# ----------------------------------------------------------------------------------------------------------------
# what is gathered inside the read scope (plain strings and numbers only: nothing live leaves the scope)
# ----------------------------------------------------------------------------------------------------------------

class _Gathered:
    def __init__(self) -> None:
        self.rules = ""
        self.learned = ""
        self.profile: List[Tuple[str, str]] = []
        self.memory: List[str] = []  # newest first
        self.computed: List[str] = []
        self.now_line = ""
        self.since: List[str] = []
        self.day_title = ""
        self.earlier: List[str] = []
        self.earlier_summary = ""
        self.after: List[str] = []
        self.has_divider = False
        self.now_hhmm = ""
        self.not_marked = ""
        self.if_time = ""
        self.not_yours = ""
        self.pending_invites = ""
        self.free = ""
        self.ahead_days: List[str] = []  # nearest first
        self.pins: List[str] = []
        self.due_soon: List[str] = []
        self.pressing: List[str] = []
        self.matched: List[str] = []
        self.corrections = ""
        self.earlier_days = ""


def _verb_context(tools: Any) -> Any:
    from thirties_core.verbs.envelope import VerbContext

    services = getattr(tools, "services", None)
    assistant = getattr(tools, "assistant", None)
    joplin = getattr(services, "joplin", None)
    return VerbContext(scheduler=tools.scheduler, joplin_engine=joplin, brain="gemini", origin="assistant",
                       plan_tools=tools, assistant_tools=assistant, services=services)


def _task_origin(db: Any, task: Any) -> str:
    from thirties_core.verbs.provenance import origin_of

    return "app" if origin_of(db, task.id, task.parent_note_id or "", task.title) == "app" else "theirs"


def _task_line(db: Any, task: Any) -> str:
    path = " › ".join(p for p in [task.parent_note_title or "", task.section or "", *list(task.path or []), task.title] if p)
    bits = [b for b in (task.urgency if task.urgency in ("now", "soon") else "",
                        f"due {task.due[5:]}" if task.due else "") if b]
    tag = f" {{{', '.join(bits)}}}" if bits else ""
    return f"- l:{task.id} {path}{tag} ({_task_origin(db, task)})"


def _gather_rules_and_ways(g: _Gathered, tools: Any) -> None:
    services = getattr(tools, "services", None)
    if services is None:
        return
    sections = _safe({}, services.profile.sections, "the profile")
    g.rules = (sections.get(RULES_SECTION) or "").strip()
    g.learned = "\n".join([ln for ln in (sections.get(LEARNED_SECTION) or "").splitlines() if ln.strip()]
                          [:MAX_LEARNED_LINES])
    for name in PROFILE_SECTIONS:
        text = (sections.get(name) or "").strip()
        if text:
            g.profile.append((name, text))
    notes = _safe([], services.memory.notes, "the memory notes")
    g.memory = [f"- m:{n.id} {n.text}" for n in reversed(notes)]
    assistant = getattr(tools, "assistant", None)
    if assistant is not None:
        stats = _safe([], assistant.statistics_facts, "the statistics")
        g.computed = [f"- {s}" for s in list(stats)[:6]]


def _mark_text(fx: Any, span: Any) -> str:
    mark = fx.mark(span)
    if mark == "calendar":
        return "[calendar]"
    if mark == "fixed":
        return "[fixed]"
    if mark == "envelope":
        if span.category.value not in ("work", "sleep"):
            return "[fixed]"
        # Work's row shows its planned hours; when it really started and ended is said beside them
        real = [f"{word} {hhmm(t)}" for word, t in (("started", span.actual_start), ("finished", span.actual_end))
                if span.category.value == "work" and t is not None]
        return f"[{', '.join([span.category.value] + real)}]"
    if mark == "routine":
        return "[routine]"
    if mark == "started":
        if span.last_going is not None and span.expected_end is not None:
            return f"[going, till ~{hhmm(span.expected_end)}]"
        return f"[started {hhmm(span.actual_start)}]" if span.actual_start is not None else "[started]"
    if mark == "placed_by_user":
        return "[yours]"
    if mark == "tied":
        ties = fx.ties(span)
        return f"[tied after p:{ties[0]}]" if ties else "[tied]"
    return "[flex]"


def _fact_text(view: Dict[str, Any], span: Any, due_today: bool) -> str:
    bits: List[str] = []
    if view.get("daylight"):
        bits.append("daylight")
    if view.get("not_before"):
        bits.append(f"not before {view['not_before']}")
    if view.get("done_by"):
        bits.append(f"done by {view['done_by']}")
    if view.get("after"):
        bits.append("after " + ", ".join(view["after"]))
    if view.get("exclusive"):
        bits.append("exclusive")
    if view.get("shares_with"):
        bits.append("shares with " + ", ".join(view["shares_with"]))
    if due_today:
        bits.append("due today")
    if view.get("minutes"):
        bits.append(f"usually {view['minutes']}m")
    if view.get("travel_minutes"):
        bits.append(f"travel {view['travel_minutes']}m")
    if view.get("time_set_by"):
        bits.append("set by someone else")
    if view.get("exact_time"):
        bits.append("shown at its exact time")
    return f" {{{', '.join(bits)}}}" if bits else ""


_STATUS_MARK = {"done": "[done]", "skipped": "[skipped]", "planned": "[unmarked]", "partial": "[partial]",
                "unknown": "[unmarked]"}


def _day_row(span: Any, plan: Any, fx: Any, shares: Dict[str, List[str]], tasks_by_id: Dict[str, Any],
             today_iso: str, past: bool) -> str:
    from thirties_core.verbs.read import _facts_view
    from thirties_core.verbs.envelope import fmt_hhmm

    view = _facts_view(span, fx, plan.day_start)
    if shares.get(span.id):
        view["shares_with"] = [f"p:{i}" for i in shares[span.id]]
    task = tasks_by_id.get(span.task_id or "")
    due_today = bool(task is not None and task.due and task.due == today_iso)
    marks = _mark_text(fx, span)
    if past:
        marks += " " + _STATUS_MARK.get(span.status.value, f"[{span.status.value}]")
    line = f" → l:{span.task_id}" if span.task_id and HEX16.match(span.task_id) else ""
    overnight = " (after midnight)" if span.start_dt.date() > plan.target_date else ""
    return (f"p:{span.id} {fmt_hhmm(span.start_dt)}–{fmt_hhmm(span.end_dt)}{overnight} {span.title} {marks}"
            f"{_fact_text(view, span, due_today)}{line}")


def _gather_day(g: _Gathered, tools: Any, ctx: Any, now: datetime) -> None:
    from thirties_core.models import SpanStatus
    from thirties_core.verbs import ops
    from thirties_core.verbs.read import _free_view, _if_time, _shares_for
    from thirties_core.verbs.plan import Facts, NoteIndex, PLANNABLE, today_of

    plan = tools.day_plan
    scheduler = tools.scheduler
    live = plan.day_start <= now < plan.day_end
    today = today_of(ctx, now)
    fx = Facts(ctx)
    shares = _safe({}, lambda: _shares_for(ctx, plan.target_date), "the shared times")
    tasks_by_id = {t.id: t for t in (getattr(getattr(tools, "services", None), "tasks", None) or [])}
    visible = sorted([s for s in plan.spans if not s.shown_only and not s.tentative], key=lambda s: s.start_dt)

    g.day_title = "" if live else f" ({plan.target_date.isoformat()}, not today)"
    earlier = [s for s in visible if live and s.end_dt <= now]
    later = [s for s in visible if s not in earlier]
    g.earlier = [_day_row(s, plan, fx, shares, tasks_by_id, today.isoformat(), True) for s in earlier]
    counts: Dict[str, int] = {}
    for s in earlier:
        key = {"planned": "unmarked", "unknown": "unmarked"}.get(s.status.value, s.status.value)
        counts[key] = counts.get(key, 0) + 1
    if earlier:
        g.earlier_summary = f"earlier: {len(earlier)} items, " + ", ".join(
            f"{n} {k}" for k, n in sorted(counts.items(), key=lambda kv: -kv[1]))
    g.after = [_day_row(s, plan, fx, shares, tasks_by_id, today.isoformat(), False) for s in later]
    g.has_divider = live
    if live:
        g.now_hhmm = hhmm(now)
        unmarked = [s for s in earlier if s.status == SpanStatus.PLANNED and s.category in PLANNABLE
                    and s.time_source not in ("running", "auto_done")]
        g.not_marked = ", ".join(f"p:{s.id}" for s in unmarked)
        lo = now.replace(second=0, microsecond=0)
    else:
        lo = plan.day_start
    hi = ops.sleep_start_of(plan)
    free = _free_view(plan, lo, hi) if hi > lo else []
    g.free = ", ".join(f"{f['start']}–{f['end']} ({f['minutes']}m"
                       + (f", {f['daylight_minutes']}m of daylight" if f["daylight_minutes"] else "") + ")"
                       for f in free[:10])
    iftime = _safe([], lambda: _if_time(ctx, NoteIndex(ctx)), "the if-there's-time lines")
    g.if_time = "; ".join(f"{i['line']} {i['text']}" if i.get("line") else i["text"] for i in iftime[:8])
    from thirties_core import not_yours
    g.not_yours = ", ".join(f"p:{s.id}" for s in _safe([], lambda: not_yours.listed(plan, scheduler.state_db),
                                                          "someone else's events"))
    pending = getattr(tools, "ambiguous_events", None) or []
    if pending:
        g.pending_invites = "; ".join(
            f"{e.summary} ({hhmm(e.start_dt)}–{hhmm(e.end_dt)})"
            for e in pending[:8] if getattr(e, "summary", "")
        )


def _gather_now(g: _Gathered, tools: Any, now: datetime) -> None:
    plan = tools.day_plan
    scheduler = tools.scheduler
    bits = [f"{now.strftime('%a')} {now.date().isoformat()} {hhmm(now)}"]
    block = plan.block_at(now) if plan.day_start <= now < plan.day_end else None
    if block is not None:
        bits.append(f"in the {hhmm(block.start_dt)} block")
    try:
        sun = f"sunrise {hhmm(plan.sunrise)}, sunset {hhmm(plan.sunset)}"
        if plan.sunrise <= now < plan.sunset:
            sun += f" (light for {_minutes(plan.sunset - now)})"
        bits.append(sun)
    except Exception:  # noqa: BLE001
        pass
    assistant = getattr(tools, "assistant", None)
    weather = _safe([], assistant.weather_facts, "the weather") if assistant is not None else []
    if weather:
        bits.append(str(weather[0]).strip().rstrip("."))
    services = getattr(tools, "services", None)
    if services is not None:
        entries = _safe([], lambda: services.energy.entries(since=now - timedelta(days=1)), "energy")
        if entries:
            last = entries[-1]
            level = last.get("level", last.get("energy", ""))
            at = _iso_hhmm(last.get("at"), now.tzinfo)
            bits.append(f"energy {level}/5" + (f" (logged {at})" if at else ""))
    if scheduler is not None:
        db = scheduler.state_db
        from thirties_core import holds
        hold = _safe(None, lambda: holds.active(db, now), "the message hold")
        if hold:
            bits.append(f"messages held until {_iso_hhmm(hold.get('ends'), now.tzinfo)}")
        from thirties_core.memory import CheckinMutes
        mutes = CheckinMutes(db)
        paused = _safe(None, lambda: mutes.paused_until(now), "the check-in pause")
        if paused is not None:
            bits.append(f"check-ins paused until {hhmm(paused.astimezone(now.tzinfo))}")
        muted = [] if paused is not None else [
            s.title for s in plan.spans
            if not s.shown_only and _safe(False, lambda s=s: mutes.is_muted(s.id, now), "a mute")]
        if muted:
            bits.append("check-ins muted for " + ", ".join(muted[:4]))
    g.now_line = " · ".join(bits)


def _gather_since(g: _Gathered, tools: Any, now: datetime, messages: Optional[List[Dict[str, Any]]]) -> None:
    """What changed without the assistant: the app's own set-up, hand moves on the Day page, corrections."""
    db = tools.scheduler.state_db
    since = ""
    for m in reversed(messages or []):
        if m.get("role") == "assistant" and m.get("at") and not m.get("hidden"):
            try:
                since = _utc_iso(datetime.fromisoformat(str(m["at"])))
            except ValueError:
                continue
            break
    if not since:
        since = _utc_iso(tools.day_plan.day_start)
    tz = now.tzinfo
    rows: List[str] = []
    with db._get_connection() as conn:
        for r in _safe([], lambda: conn.execute(
                "SELECT undo_id, summary FROM verb_calls WHERE origin = 'app' AND dry_run = 0 AND ok = 1 "
                "AND at > ? ORDER BY at", (since,)).fetchall(), "the app's own set-up"):
            rows.append(f"- app: {str(r['summary'])[:140]} [{r['undo_id']}]")
        import json
        for r in _safe([], lambda: conn.execute(
                "SELECT span_id, title, change, before, after FROM plan_changes WHERE at > ? AND tool = '' "
                "AND via LIKE 'Day page%' ORDER BY at", (since,)).fetchall(), "hand moves"):
            try:
                a = json.loads(r["before"] or "{}")
                b = json.loads(r["after"] or "{}")
            except ValueError:
                a, b = {}, {}
            what = {"added": "added", "removed": "took off"}.get(r["change"], "moved")
            span = ""
            if a.get("start_dt") and b.get("start_dt") and a["start_dt"] != b["start_dt"]:
                span = f" {_iso_hhmm(a['start_dt'], tz)}→{_iso_hhmm(b['start_dt'], tz)}"
            rows.append(f"- they {what} p:{r['span_id']} {r['title']}{span}")
        for r in _safe([], lambda: conn.execute(
                "SELECT item_id, kind, via, field, user_set FROM corrections WHERE at > ? AND via IN "
                "('joplin_hand', 'day_page') AND item_id LIKE 'l:%' ORDER BY at", (since,)).fetchall(),
                       "hand edits"):
            rows.append(f"- they changed {r['item_id']} by hand ({r['kind']})")
    g.since = list(dict.fromkeys(rows))


def _gather_ahead(g: _Gathered, tools: Any, ctx: Any, now: datetime) -> None:
    from thirties_core.verbs.plan import Facts, today_of

    scheduler = tools.scheduler
    today = today_of(ctx, now)
    fx = Facts(ctx)
    for offset in range(1, 8):
        day = today + timedelta(days=offset)
        plan = _safe(None, lambda d=day: scheduler.build_day_plan(d)[0], "a coming day")
        if plan is None:
            continue
        spans = sorted([s for s in plan.spans if not s.shown_only and not s.tentative], key=lambda s: s.start_dt)
        has_work = any(s.category.value == "work" for s in spans)
        shown, flex = [], 0
        for s in spans:
            if s.category.value in ("work", "sleep"):
                continue
            mark = fx.mark(s)
            if mark in ("flexible", "tied", "routine"):
                flex += 1
                continue
            shown.append(f"{s.title} {hhmm(s.start_dt)} [{mark.replace('placed_by_user', 'yours')}]")
        parts = ([] if has_work else ["Work off"]) + shown[:4] + ([f"{flex} flexible"] if flex else [])
        label = "Tomorrow" if offset == 1 else day.strftime("%a")
        g.ahead_days.append(f"{label} {day.strftime('%m-%d')}: " + (" · ".join(parts) if parts else "nothing planned"))
    services = getattr(tools, "services", None)
    tasks = list(getattr(services, "tasks", None) or [])
    try:
        from thirties_core.horizons import HorizonPlanner, period_of
        planner = HorizonPlanner(tools, tasks)
        week = period_of("week", today, planner.week_start)
        by_id = {t.id: t for t in tasks}
        for r in planner.plan_items(week):
            if r.get("status") in ("open", "scheduled") and r.get("item_id") in by_id:
                g.pins.append(f"l:{r['item_id']} {by_id[r['item_id']].title}")
    except Exception as e:  # noqa: BLE001
        logger.debug("Context: no period pins: %s", e)
    horizon = (today + timedelta(days=7)).isoformat()
    due = sorted((t for t in tasks if t.due and t.due <= horizon), key=lambda t: t.due)
    g.due_soon = [f"l:{t.id} {t.title} due {t.due[5:]}" for t in due[:8]]


def _gather_lists(g: _Gathered, tools: Any, now: datetime, user_message: str) -> None:
    services = getattr(tools, "services", None)
    tasks = list(getattr(services, "tasks", None) or [])
    if not tasks:
        return
    db = tools.scheduler.state_db
    horizon = (now.date() + timedelta(days=7)).isoformat()
    seen = set()
    # the Today and routine notes are the day's own list: THE DAY shows them (with → l:<id>), not this part
    pressing = [t for t in tasks if t.list_role not in ("today", "routine")
                and ((t.urgency in ("now", "soon") and not getattr(t, "guessed", False))
                     or (t.due and t.due <= horizon))]
    for t in pressing:
        if t.id not in seen:
            seen.add(t.id)
            g.pressing.append(_task_line(db, t))
    if user_message.strip():
        from thirties_core.assistant_tools import backlog_match, rank_tasks
        for t in rank_tasks(tasks, user_message, limit=8):
            if t.id not in seen and backlog_match(user_message, t) in ("same", "similar"):
                seen.add(t.id)
                g.matched.append(_task_line(db, t))


def _gather_earlier_days(g: _Gathered, tools: Any, now: datetime) -> None:
    from thirties_core.memory import ConversationStore

    store = ConversationStore(tools.scheduler.state_db)
    today = tools.day_plan.target_date
    lines: List[str] = []
    for back in range(1, EARLIER_DAYS + 1):
        day = today - timedelta(days=back)
        summaries = [c.summary.strip().replace("\n", " ") for c in store.for_day(day) if c.summary.strip()]
        if summaries:
            lines.append(f"{day.strftime('%a')}: " + " ".join(summaries)[:220])
    g.earlier_days = "Earlier days: " + " ".join(lines) if lines else ""


def gather(tools: Any, now: datetime, user_message: str = "",
           messages: Optional[List[Dict[str, Any]]] = None) -> _Gathered:
    """Read everything the context needs, inside a read scope that always rolls back."""
    g = _Gathered()
    scheduler = getattr(tools, "scheduler", None)
    if scheduler is None:  # no database: the rules and ways (if any) and the clock, nothing else
        _gather_rules_and_ways(g, tools)
        _gather_now(g, tools, now)
        return g
    from thirties_core.verbs.scope import VerbScope

    ctx = _verb_context(tools)
    db = scheduler.state_db
    with VerbScope(db.db_path, is_write=False, now=now, db=db) as scope:
        try:
            _gather_rules_and_ways(g, tools)
            _gather_now(g, tools, now)
            _safe(None, lambda: _gather_since(g, tools, now, messages), "what changed since the last turn")
            _safe(None, lambda: _gather_day(g, tools, ctx, now), "the day")
            _safe(None, lambda: _gather_ahead(g, tools, ctx, now), "the days ahead")
            _safe(None, lambda: _gather_lists(g, tools, now, user_message), "the lists")
            _safe(None, lambda: _gather_earlier_days(g, tools, now), "the earlier days")
            from thirties_core.verbs.journal import format_corrections_for_context
            g.corrections = _safe("", lambda: format_corrections_for_context(db, days=14, limit=10, tz=now.tzinfo),
                                  "the recent corrections")
        finally:
            scope.rollback()  # reading never writes
    return g


# ----------------------------------------------------------------------------------------------------------------
# rendering (with the trim steps)
# ----------------------------------------------------------------------------------------------------------------

def _section(title: str, body: str, cap: int) -> str:
    body = body.strip()
    return f"## {title}\n{_cap(body, cap)}" if body else ""


def _render_rules(g: _Gathered) -> str:
    rules = g.rules
    if len(rules) > RULES_CAP:  # never trimmed away: the newest are kept, and the log says so
        logger.warning("Context: approved rules exceed cap; trimming oldest.")
        rules = "\n".join(rules.splitlines()[-40:])[-RULES_CAP:]
    return f"## THEIR RULES\n{rules}" if rules.strip() else ""


def _render_ways(g: _Gathered, level: int) -> str:
    parts: List[str] = []
    if g.learned:
        parts.append("What you've learned (your own notes, not rules):\n" + g.learned)
    if g.profile:
        parts.append("Profile:\n" + "\n".join(f"### {n}\n{t}" for n, t in g.profile))
    memory = g.memory
    if level >= 1:  # oldest notes go first
        memory = memory[:max(5, len(memory) // 2)] if level == 1 else memory[:5] if level == 2 else []
    if memory:
        parts.append("Memory notes (newest first):\n" + "\n".join(memory))
    computed = g.computed if level < 3 else []
    if computed:
        parts.append("Computed (from the app's statistics, not the user's words):\n" + "\n".join(computed))
    return _section("THEIR WAYS", "\n\n".join(parts), WAYS_CAP)


def _render_since(g: _Gathered) -> str:
    rows = list(g.since)
    body = "\n".join(rows)
    while len(body) > SINCE_CAP and len(rows) > 1:  # the oldest go first
        rows = rows[1:]
        body = f"(+{len(g.since) - len(rows)} more earlier)\n" + "\n".join(rows)
    return _section("SINCE YOUR LAST TURN", body, SINCE_CAP + 60)


def _render_day(g: _Gathered, level: int) -> str:
    lines: List[str] = []
    if level >= 1 and g.earlier_summary:
        lines.append(g.earlier_summary)
    else:
        lines += g.earlier
    if g.has_divider:
        lines.append(f"-- after now ({g.now_hhmm}) --")
    lines += g.after
    if g.not_marked:
        lines.append("Not marked yet: " + g.not_marked)
    if g.if_time:
        lines.append("If there's time: " + g.if_time)
    if g.not_yours:
        lines.append("Not yours today: " + g.not_yours)
    if g.pending_invites:
        lines.append("Pending invites: " + g.pending_invites)
    if g.free:
        lines.append("Free after now: " + g.free if g.has_divider else "Free: " + g.free)
    return _section("THE DAY" + g.day_title, "\n".join(lines), DAY_CAP)


def _render_ahead(g: _Gathered, level: int) -> str:
    days = list(g.ahead_days)
    if level >= 1:  # farthest days first
        days = days[:max(1, len(days) - 2 * level)]
    lines = list(days)
    if g.pins and level < 3:
        lines.append("This week (pinned): " + "; ".join(g.pins[:6]))
    if g.due_soon and level < 3:
        lines.append("Due soon: " + "; ".join(g.due_soon))
    return _section("AHEAD", "\n".join(lines), AHEAD_CAP)


def _render_lists(g: _Gathered, level: int) -> str:
    pressing, matched = list(g.pressing), list(g.matched)
    room = MAX_LIST_LINES
    if level >= 1:  # matched items are kept last
        pressing = pressing[:max(3, room // (2 * level))]
    if level >= 3:
        pressing = []
    lines = (pressing + matched)[:room]
    return _section("RELEVANT LISTS", "\n".join(lines), LISTS_CAP)


def _render_corrections(g: _Gathered) -> str:
    return _section("RECENT CORRECTIONS", g.corrections, CORRECTIONS_CAP)


def render_system(g: _Gathered, trim: Dict[str, int], after_prompt: str = "") -> str:
    parts = [load_prompt(), after_prompt.strip(), _render_rules(g), _render_ways(g, trim["memory"]),
             _section("NOW", g.now_line, NOW_CAP), _render_since(g), _render_day(g, trim["earlier"]),
             _render_ahead(g, trim["ahead"]), _render_lists(g, trim["lists"]), _render_corrections(g)]
    return "\n\n".join(p for p in parts if p)


# ----------------------------------------------------------------------------------------------------------------
# today's conversation as chat turns
# ----------------------------------------------------------------------------------------------------------------

_MODEL_KEYS = ("role", "content", "tool_calls", "tool_call_id", "name")


def _is_spent(m: Dict[str, Any]) -> bool:
    return bool(m.get("display_only") or m.get("spent"))


def _turn_start(messages: List[Dict[str, Any]]) -> int:
    """Where the turn under way begins: right after the last reply the user was shown. What follows it (the
    user's words, a note from the app, the calls and reports so far, a check) is this turn's."""
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m.get("role") == "assistant" and not m.get("hidden") and not m.get("tool_calls") \
                and str(m.get("content") or "").strip():
            return i + 1
    return 0


def _keeps_from_earlier_turn(m: Dict[str, Any]) -> bool:
    return (m.get("role") in ("user", "assistant") and not m.get("hidden") and not m.get("tool_calls")
            and not _is_spent(m) and not str(m.get("content") or "").startswith("[System check")
            and bool(str(m.get("content") or "").strip()))


def chat_turns(messages: Optional[List[Dict[str, Any]]], trim: int = 0) -> List[Dict[str, Any]]:
    """Today's conversation as the model reads it. Earlier turns are the user's words and the replies they saw;
    the turn under way keeps its calls and their reports. Spent drafts and check rounds of earlier turns are
    stripped (a check lives only within its turn). ``trim``: how much of the older talk to fold."""
    msgs = [m for m in (messages or []) if m.get("role") != "system"]
    start = _turn_start(msgs)
    out: List[Dict[str, Any]] = []
    before = 0  # how many of ``out`` come from turns before the one under way
    for i, m in enumerate(msgs):
        if i < start:
            if not _keeps_from_earlier_turn(m):
                continue
            before += 1
        elif _is_spent(m):
            continue
        out.append({k: m[k] for k in _MODEL_KEYS if k in m})
    limit = TALK_CAP // (1 + trim)
    total = sum(len(str(m.get("content") or "")) for m in out)
    if total <= limit and trim == 0:
        return out
    keep_from = 0  # fold the oldest earlier turns into one line
    while total > limit and keep_from < before - 1:
        total -= len(str(out[keep_from].get("content") or ""))
        keep_from += 1
    if keep_from == 0:
        return out
    said = [str(m.get("content") or "").replace("\n", " ")[:60] for m in out[:keep_from] if m.get("role") == "user"]
    note = CONTEXT_PREFIX + ("earlier today: they said " + "; ".join(said) if said
                             else "earlier today: some talk, left out here.")
    return [{"role": "user", "content": note}] + out[keep_from:]


def earlier_days_message(g_or_text: Any) -> Optional[Dict[str, Any]]:
    text = g_or_text if isinstance(g_or_text, str) else getattr(g_or_text, "earlier_days", "")
    return {"role": "user", "content": CONTEXT_PREFIX + text} if text else None


# ----------------------------------------------------------------------------------------------------------------
# the entry point
# ----------------------------------------------------------------------------------------------------------------

def build(tools: Any, now: datetime, user_message: str = "",
          messages: Optional[List[Dict[str, Any]]] = None, *, after_prompt: str = "") -> Tuple[str, List[Dict[str, Any]]]:
    """The system text and the chat turns for one model call. Pure: it never writes. ``after_prompt`` is static
    text that follows the principles prompt (how the engine carries tool calls), kept up front so the stable
    static portion of the system prompt remains a single prefix."""
    g = gather(tools, now, user_message, messages)
    trim = {key: 0 for key, _ in TRIM_ORDER}
    turns = chat_turns(messages, trim["talk"])
    text = render_system(g, trim, after_prompt)
    total = est_tokens(text) + sum(est_tokens(str(m.get("content") or "")) for m in turns)
    for key, steps in TRIM_ORDER:
        while total > TOKEN_BUDGET and trim[key] < steps:
            trim[key] += 1
            turns = chat_turns(messages, trim["talk"])
            text = render_system(g, trim, after_prompt)
            total = est_tokens(text) + sum(est_tokens(str(m.get("content") or "")) for m in turns)
    earlier = earlier_days_message(g)
    return text, ([earlier] if earlier else []) + turns
