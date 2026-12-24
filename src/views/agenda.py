"""The day at a glance: what's not marked yet, now and next, and what got done.

The plan is a sketch; this page shows where the day stands. What's past with
nothing said comes first (not assumed done; being behind is common), with buttons
to say what happened; now and next can be marked too (things get done early).
What's done shows when it was done (the block it ended in, or the time the user
gave), greyed (a session on something ongoing reads "worked on"; what went moot
unreported reads "not reported"). Replan asks the assistant to lay the rest of
today out again. Someone else's
calendar events ("show only") and unanswered invites are shown, dimmed, but never
make the user busy.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from gi.repository import Adw, GLib, Gtk, Pango

from thirties_core.clock import format_clock, thirty_ceil, thirty_of
from thirties_core.models import DayPlan, EventSpan, SpanCategory, SpanStatus
from thirties_core.plan_tools import NOT_DONE
from thirties.views import busy

Tool = Callable[[str, dict], str]  # run a schedule tool by name; returns its result

# A card with two or more items to mark: one press for all of them
ALL_DONE_TIP = "Mark all done"
SKIP_ALL_TIP = "Skip all"

# If there's time (if_time.py)
IF_TIME_TITLE = "If there's time"
IF_TIME_DONE = "Done"
IF_TIME_SCHEDULE = "Schedule it"
IF_TIME_NOT_TODAY = "Not today"
IF_TIME_TOMORROW = "Tomorrow"
IF_TIME_WEEK = "Later this week"
IF_TIME_SKIP = "Skip"
# The days ahead, pencilled in (week_draft.py): a draft, not the plan
DRAFT_TITLE = "Pencilled in"
# Not yours today (not_yours.py)
NOT_YOURS_TITLE = "Not yours today"
NOT_YOURS_HIDE = "Hide for today"
NOT_YOURS_NOT_MINE = "Not mine, every time"
NOT_YOURS_MINE = "Mine too, every time"  # the user's too: on their plan, the whole series (others_events.py)
NOT_YOURS_MENU = "Whose is this?"
NOT_YOURS_SWITCH = "Show other people's events"
NOT_YOURS_SHOW = "Show"


def _flexible(span: EventSpan) -> bool:
    return span.category in (SpanCategory.ACTIVITY, SpanCategory.TASK) and not span.tentative


def _markable(span: EventSpan) -> bool:
    """Planned activities, and calendar events too: an event is something you'd mark done, and its outcome is kept
    in Thirties without touching the calendar (soak friction 1)."""
    return _flexible(span) or (span.category == SpanCategory.CALENDAR and not span.tentative and not span.shown_only)


def _takes_time(span: EventSpan) -> bool:
    """Someone else's event and an unanswered invite are shown, but the user isn't busy with them."""
    return not span.shown_only and not span.tentative


BEHIND_TITLE = "Not marked yet"
REPLAN_DIRECTIVE = (
    "UI action: Replan today starting from the current block. Review every open entry — "
    "both unmarked earlier items (unfinished routine steps or tasks still worth doing) and "
    "upcoming flexible items — and lay out the remaining schedule while preserving calendar "
    "appointments and sleep. Apply directly; reply concisely with the updated times."
)


def assistant_available(manager, config) -> tuple[bool, str]:
    """Whether the active assistant can take a turn right now."""
    if manager is None:
        return False, "No day is loaded."
    from thirties_core import agent_demo
    if agent_demo.for_manager(manager):
        return True, ""
    engine = getattr(getattr(manager, "brain", None), "inference_engine", None)
    if engine is not None and callable(getattr(engine, "is_available", None)):
        try:
            if engine.is_available():
                return True, ""
        except Exception:
            pass
    from thirties_core.brains import brain_unavailable_reason
    why = brain_unavailable_reason(getattr(manager, "brain_name", "frontier"), config)
    return (False, why) if why else (True, "")


def schedule_done_notice(manager, title: str) -> str:
    """Deterministic confirmation toast read from the updated plan (never raw model text)."""
    clean = str(title or "").strip()
    tools = getattr(manager, "tools", None) if manager is not None else None
    if tools is not None:
        from thirties_core.if_time import on_plan_today
        span = on_plan_today(tools, clean)
        if span is not None:
            return f'Scheduled "{clean}" for {format_clock(span.start_dt)}.'
    return f'Updated plan for "{clean}".'


def schedule_item_directive(title: str) -> str:
    """Silent directive for the 'Schedule it' button on an 'If there's time' row or chip."""
    clean = str(title).strip()
    return (
        f'UI action: Place "{clean}" (currently under If there\'s time) into a timed block today '
        "at the best available slot, shifting flexible blocks if needed and linking its home list if present. "
        "The untimed copy leaves that section once scheduled. "
        "Apply directly; reply with one brief line stating the chosen time."
    )


def request_schedule_item(
    title: str,
    manager,
    config,
    run_async: Callable[..., None],
    notify: Callable[[str], None],
    *,
    is_busy: bool = False,
) -> bool:
    """Dispatch 'Schedule it' as a background directive."""
    clean = str(title or "").strip()
    if manager is None or not clean:
        return False
    if is_busy:
        notify("Wait for the current action to finish.")
        return False
    ok, why = assistant_available(manager, config)
    if not ok:
        notify(f"Unable to schedule: {why}" if why else "Unable to schedule: assistant unavailable.")
        return False
    run_async(
        schedule_item_directive(clean),
        f'Scheduling "{clean}"…',
        lambda m: schedule_done_notice(m, clean),
        promote_if_time=clean,
    )
    return True


def plan_snapshot(manager) -> Dict[str, tuple]:
    """Non-envelope span timings keyed by id for diffing after replan."""
    plan = getattr(manager, "day_plan", None) if manager is not None else None
    if plan is None:
        return {}
    return {
        s.id: (s.start_dt, s.end_dt, s.status)
        for s in plan.spans
        if not s.is_envelope
    }


def replan_done_notice(before: Dict[str, tuple], manager) -> str:
    """Deterministic confirmation toast comparing plan spans before and after Replan (never raw model text)."""
    after = plan_snapshot(manager)
    changed = sum(1 for sid in (set(before) | set(after)) if before.get(sid) != after.get(sid))
    if changed == 0:
        return "Schedule kept as is."
    if changed == 1:
        return "Replanned today (1 change)."
    return f"Replanned today ({changed} changes)."


def replan_directive(work_ended: Optional[datetime] = None) -> str:
    """Directive for the Replan button (and for 'Work done, replan the day', with work's finish time)."""
    if work_ended is None:
        return REPLAN_DIRECTIVE
    return (
        f"UI action: Work ended at {format_clock(work_ended)}. "
        "Replan today from after work onward. Review every open entry — "
        "both unmarked earlier items (including anything that overlapped with work, unfinished routine steps, "
        "or tasks still worth doing) and upcoming flexible items — and lay out the remaining schedule while "
        "preserving calendar appointments and sleep. Apply directly; reply concisely with the updated times."
    )


def request_replan(
    manager,
    config,
    run_async: Callable[..., None],
    notify: Callable[[str], None],
    *,
    is_busy: bool = False,
    work_ended: Optional[datetime] = None,
) -> bool:
    """Dispatch Replan as a background directive."""
    if manager is None:
        return False
    if is_busy:
        notify("Wait for the current action to finish.")
        return False
    ok, why = assistant_available(manager, config)
    if not ok:
        notify(f"Unable to replan: {why}" if why else "Unable to replan: assistant unavailable.")
        return False
    before = plan_snapshot(manager)
    run_async(replan_directive(work_ended), "Replanning today…", lambda m: replan_done_notice(before, m))
    return True


PLAN_TODAY_DIRECTIVE = (
    "UI action: Build today's schedule now using the morning facts (due routines, "
    "calendar events, urgent tasks, and yesterday's leftovers). Skip meals, past one-time events, and "
    "evergreen free-time items when triaging leftovers; place what belongs today directly on the plan and "
    "file remaining tasks onto Before today with a concrete timeframe and short reason. "
    "Apply directly and summarize briefly."
)


def plan_today_done_notice(before: Dict[str, tuple], manager) -> str:
    """Deterministic confirmation toast after Plan today completes."""
    after = plan_snapshot(manager)
    added = sum(1 for sid in after if sid not in before)
    if added == 0:
        return "Today's plan is ready."
    if added == 1:
        return "Planned today (1 item added)."
    return f"Planned today ({added} items added)."


def request_plan_today(
    manager,
    config,
    run_async: Callable[..., None],
    notify: Callable[[str], None],
    *,
    is_busy: bool = False,
) -> bool:
    """Dispatch Plan today as a silent background morning build (chat stays closed)."""
    if manager is None:
        return False
    if is_busy:
        notify("Wait for the current action to finish.")
        return False
    ok, why = assistant_available(manager, config)
    if not ok:
        notify(f"Unable to plan today: {why}" if why else "Unable to plan today: assistant unavailable.")
        return False
    before = plan_snapshot(manager)
    run_async(
        PLAN_TODAY_DIRECTIVE,
        "Planning today…",
        lambda m: plan_today_done_notice(before, m),
        morning_build=True,
    )
    return True

GUTTER = 60  # px: the block times' column, to the left of the cards


def short_clock(dt: datetime) -> str:
    """'11 AM', '5:15 PM': the minutes only when there are some (10-31: the times were too busy)."""
    return format_clock(dt).replace(":00 ", " ")


def _block_end(span: EventSpan) -> datetime:
    return thirty_ceil(span.end_dt)


# What each untimed list offers: (Done, Schedule it, the "not now" menu's label and its choices)
IF_TIME_CHOICES = (IF_TIME_NOT_TODAY, (("tomorrow", IF_TIME_TOMORROW), ("week", IF_TIME_WEEK), ("skip", IF_TIME_SKIP)))


def untimed_actions(title: str, choices: tuple, act: Callable[[str, str], None]) -> tuple:
    """An untimed item's actions, the same on the Agenda and the Timeline: Done (a tick), Schedule it, and a
    menu to put it off. Returns (done, schedule, later, the menu's box); each calls ``act(title, action)``."""
    later_label, later_choices = choices
    done = Gtk.Button(icon_name="object-select-symbolic", valign=Gtk.Align.CENTER, tooltip_text=IF_TIME_DONE)
    done.add_css_class("flat")
    done.set_cursor_from_name("pointer")
    done.update_property([Gtk.AccessibleProperty.LABEL], [f"{IF_TIME_DONE}: {title}"])
    done.connect("clicked", lambda _b: act(title, "done"))
    schedule = Gtk.Button(label=IF_TIME_SCHEDULE, valign=Gtk.Align.CENTER)
    schedule.add_css_class("flat")
    schedule.connect("clicked", lambda _b: act(title, "schedule"))
    later = Gtk.MenuButton(label=later_label, valign=Gtk.Align.CENTER)
    later.add_css_class("flat")
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=6, margin_bottom=6,
                  margin_start=6, margin_end=6)
    pop = Gtk.Popover(child=box)
    for action, label in later_choices:
        b = Gtk.Button(label=label)
        b.add_css_class("flat")
        b.connect("clicked", lambda _b, a=action: (pop.popdown(), act(title, a)))
        box.append(b)
    later.set_popover(pop)
    return done, schedule, later, box


def _draft_span(d: Dict[str, Any], start: datetime) -> EventSpan:
    """A drafted item as a span, only so it's titled like every other row (short title, never a raw id)."""
    return EventSpan(f"draft:{d.get('task_id') or d.get('title')}", str(d.get("title") or ""), start,
                     start + timedelta(minutes=int(d.get("minutes") or 30)), SpanCategory.TASK,
                     task_id=d.get("task_id") or None)


def _children(widget: Gtk.Widget) -> List[Gtk.Widget]:
    """Every widget under one, in order."""
    out, child = [], widget.get_first_child()
    while child is not None:
        out.append(child)
        out += _children(child)
        child = child.get_next_sibling()
    return out


class AgendaPage(Gtk.ScrolledWindow):

    def __init__(self, run_tool: Optional[Tool] = None, on_replan: Optional[Callable[[], None]] = None,
                 on_schedule_item: Optional[Callable[[str], None]] = None,
                 on_plan_today: Optional[Callable[[], None]] = None) -> None:
        super().__init__(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.run_tool, self.on_replan, self.on_schedule_item = run_tool, on_replan, on_schedule_item
        # [(name, args)] run together and redrawn once (set by the window); else one run_tool at a time
        self.run_tools: Optional[Callable[[List[tuple]], Any]] = None
        # span -> the name of the routine it's a step of, or None
        self.routine_of: Callable[[EventSpan], Optional[str]] = lambda span: None
        self.on_plan_today = on_plan_today
        self.day_planned: Callable[[], bool] = lambda: True
        self.plan_today_btn: Optional[Gtk.Button] = None
        self._tz = None
        self._work_step = None
        self.work_btn = None
        self.work_replan_btn = None
        self.busy: Optional[tuple] = None  # the action still running (set_busy), its button shows a spinner
        self._last: Optional[tuple] = None  # (plan, now) as last drawn
        self.if_time_rows: Dict[str, tuple] = {}
        self.on_notice: Optional[Callable[[str], None]] = None
        self.ongoing: Callable[[EventSpan], bool] = lambda span: False
        # span -> bool: external calendar events, and items the user asked to see at their clock time, keep their
        # clock start; everything else shows on its half-hour block
        self.fixed: Callable[[EventSpan], bool] = lambda span: (
            span.source == "calendar" or span.category == SpanCategory.CALENDAR or span.exact_time
        )
        self.read_tool: Optional[Tool] = None  # a read-only tool, run without refreshing (set by the window)
        self.paused: Callable[[], str] = lambda: ""  # "Check-ins paused until 6:30 AM" while they are (the window)
        # the one switch for other people's events: read, and changed (the window saves it and redraws)
        self.show_theirs: Callable[[], bool] = lambda: True
        # after a work button's log_day_times: the window's hook (the rest of the day is replanned from it)
        self.on_work_times: Callable[[str], None] = lambda result: None
        # plan -> the day's draft [{"title", "start", "minutes"}] for a later day (week draft); [] otherwise
        self.drafts: Optional[Callable[[DayPlan], List[Dict[str, Any]]]] = None
        self.set_show_theirs: Callable[[bool], None] = lambda on: None
        # an item's short title and its description (11-06: no raw lines, markdown or ids on screen); the window
        # sets these to read the user's own notes and known ids too
        from thirties_core.titles import split_title
        self.title_for: Callable[[EventSpan], str] = lambda span: split_title(span.title)[0]
        self.describe: Callable[[EventSpan], str] = lambda span: split_title(span.title)[1]
        self.page = Adw.PreferencesPage()
        self.set_child(self.page)
        self.groups: dict[str, Adw.PreferencesGroup] = {}
        self.replan_btn = Gtk.Button(label="Replan", valign=Gtk.Align.CENTER,
                                     tooltip_text="Ask the assistant to replan the rest of today")
        self.replan_btn.add_css_class("flat")
        self.replan_btn.connect("clicked", self._on_replan)

    # --- building ---

    def _on_plan_today(self, _button) -> None:
        if self.on_plan_today is not None:
            self.on_plan_today()

    def _on_resume(self, _button) -> None:
        out = self.run_tool("unmute_checkins", {}) if self.run_tool else ""
        if out and self.on_notice:
            self.on_notice(out)

    def _group(self, key: str, title: str) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=title)
        self.page.add(group)
        self.groups[key] = group
        return group

    def set_busy(self, key: Optional[tuple]) -> None:
        """The action running in the background: ("plan_today",), ("replan",), ("work_replan",),
        ("schedule", title), or None once it has finished."""
        before, self.busy = self.busy, key
        # "Work done, replan the day" has left Work's row by now (the finish is recorded): redraw to keep it
        if ("work_replan",) in (before, key) and before != key and self._last is not None:
            self.refresh(*self._last)
        else:
            self._show_busy()

    def _show_busy(self) -> None:
        buttons = [(("plan_today",), self.plan_today_btn), (("replan",), self.replan_btn),
                   (("work_replan",), self.work_replan_btn)]
        buttons += [(("schedule", title.strip()), row[1]) for title, row in self.if_time_rows.items()]
        for key, button in buttons:
            if button is not None:
                busy.show(button, key == self.busy)

    def refresh(self, plan: DayPlan, now: Optional[datetime]) -> None:
        self._last = (plan, now)
        self._build(plan, now)
        self._show_busy()

    def _build(self, plan: DayPlan, now: Optional[datetime]) -> None:
        self._tz = plan.sunrise.tzinfo
        from thirties_core.day_actions import work_step
        self._work_step = work_step(plan, now) if self.run_tool is not None else None  # on Work's own row
        if self.busy == ("work_replan",) and now is not None:
            from thirties_core.day_actions import WORK_END
            from thirties_core.day_times import work_span
            work = work_span(plan)
            self._work_step = (WORK_END, work) if work is not None else self._work_step
        self.work_btn = None
        self.work_replan_btn = None
        self.plan_today_btn = None
        for group in self.groups.values():
            if group is self.groups.get("now"):
                group.set_header_suffix(None)
            self.page.remove(group)
        self.groups = {}
        self.not_yours_rows = {}
        self.if_time_rows = {}
        from thirties_core.calendar_engine import unread_text
        unread = unread_text(plan.calendar_unread)
        if unread:  # first: an empty-looking day may not be free
            row = Adw.ActionRow(title=unread, use_markup=False)
            row.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic"))
            self._group("calendar_unread", "").add(row)
        paused = self.paused() if now is not None else ""
        if paused:  # quiet, with the way back
            row = Adw.ActionRow(title=paused, use_markup=False)
            row.add_prefix(Gtk.Image(icon_name="notifications-disabled-symbolic"))
            self.resume_btn = Gtk.Button(label="Resume", valign=Gtk.Align.CENTER)
            self.resume_btn.add_css_class("flat")
            self.resume_btn.connect("clicked", self._on_resume)
            row.add_suffix(self.resume_btn)
            self._group("paused", "").add(row)
        planned = True
        if now is not None:
            try:
                planned = bool(self.day_planned())
            except Exception:
                planned = True
        if now is not None and not planned:
            row = Adw.ActionRow(title="Today isn't planned yet", use_markup=False)
            btn = Gtk.Button(label="Plan today", valign=Gtk.Align.CENTER,
                             tooltip_text="Ask the assistant to build today's schedule")
            btn.add_css_class("suggested-action")
            btn.add_css_class("pill")
            btn.connect("clicked", self._on_plan_today)
            row.add_suffix(btn)
            self.plan_today_btn = btn
            self._group("plan_today", "").add(row)
        theirs = [s for s in plan.spans_in_view() if s.shown_only]
        spans = [s for s in plan.spans_in_view() if not s.shown_only]  # someone else's: their own section, last
        # gone by with nothing said (marked "not reported"): not done, so never under Done; still to sort out. What's
        # not marked yet is the one rule the chat's list uses too (not_marked.py)
        from thirties_core.not_marked import unmarked_spans
        unreported = [s for s in unmarked_spans(spans, None) if _markable(s)]
        if now is None:  # another day: the plan as it stands, and its record if it's past
            self._fill(self._group("plan", "The plan"), [s for s in spans if s.status == SpanStatus.PLANNED], now)
            self._fill_drafts(plan)
            if unreported:  # still to sort out, there too
                self._fill(self._group("behind", BEHIND_TITLE), unreported, now, behind=True)
            self._fill_done(spans)
            self._fill_not_yours(theirs, today=False)
            return
        # In blocks, as the cards say (10-31: one 11:00 block was split across Now and Next, and a 9:00 item was
        # "past" at 9:06): an item is now through its whole last thirty, and past only once that's over.
        block = thirty_of(now)
        # a calendar event too: past its time with nothing said, it waits here rather than vanish from the day
        behind = [s for s in unmarked_spans(spans, block) if _markable(s)]
        if behind:  # first: being behind is common, and these are what to sort out
            self._fill(self._group("behind", BEHIND_TITLE), behind, now, behind=True)
        def on_now(s: EventSpan) -> bool:  # Work by when it really began or ended, whatever its planned hours
            real = s.as_happened()
            return thirty_of(real.start_dt) <= block < _block_end(real) and (not s.is_envelope or real.covers(now))
        current = [s for s in spans if s.status == SpanStatus.PLANNED and on_now(s)]
        group = self._group("now", "Now")
        if planned:
            group.set_header_suffix(self.replan_btn)
        if any(_takes_time(s) for s in current):
            self._fill(group, current, now, current=True)
        else:
            following = [s for s in spans if thirty_of(s.start_dt) > block and s.status == SpanStatus.PLANNED
                         and _takes_time(s)]
            until = f" until {short_clock(min(self._when(s) for s in following))}" if following else ""
            # in the time column: when the free stretch began, so the row lines up with the rest (11-05)
            began = max((_block_end(s) for s in plan.as_happened().spans_in_view() if _takes_time(s)
                         and s.status != SpanStatus.SKIPPED and _block_end(s) <= block), default=None)
            if began is None:
                began = next((s.end_dt for s in spans if s.category == SpanCategory.SLEEP and s.end_dt <= now),
                             plan.day_start)
            self._add_blocks(group, [(thirty_of(began), Adw.ActionRow(title=f"Free{until}"))])
            if current:  # someone else's event, or an invite, happening now: shown under "Free", dimmed
                self._fill(group, current, now)
        upcoming = [s for s in spans if thirty_of(s.as_happened().start_dt) > block and s.status == SpanStatus.PLANNED]
        listed = {s.id for s in (current if any(_takes_time(x) for x in current) else []) + upcoming}
        self._fill_today_rows(now, listed)  # work started or finished: a tap
        if upcoming:
            self._fill(self._group("next", "Next"), upcoming, now, ahead=True)
        self._fill_if_time()  # after the day's timed items
        # no "on the list, no time yet" section on Today any more (11-06): today's items are placed on the
        # schedule, and what's left from before is in the Before today tab
        self._fill_done(spans)
        self._fill_not_yours(theirs, today=True)

    def _work_button(self, row: Adw.ActionRow) -> None:
        """Work's row gets its button: Started work, then Finished work (the time of the tap, log_day_times)."""
        from thirties_core.day_actions import (WORK_END, WORK_END_REPLAN_LABEL, WORK_END_REPLAN_TIP, WORK_LABELS,
                                               work_line)
        kind, work = self._work_step
        row.set_subtitle(work_line(work))
        replanning = self.busy == ("work_replan",)  # only the pressed button stays, until the replan is in
        button = Gtk.Button(label=WORK_LABELS[kind], valign=Gtk.Align.CENTER, tooltip_text=f"{WORK_LABELS[kind]} now")
        button.add_css_class("flat")
        button.connect("clicked", lambda _b, k=kind: self._work(k))
        if not replanning:
            row.add_suffix(button)
        self.work_btn = button
        self.work_replan_btn = None
        if kind == WORK_END:  # finishing, and asking the assistant to replan
            again = Gtk.Button(label=WORK_END_REPLAN_LABEL, valign=Gtk.Align.CENTER, tooltip_text=WORK_END_REPLAN_TIP)
            again.add_css_class("flat")
            again.connect("clicked", lambda _b, k=kind: self._work(k, replan=True))
            row.add_suffix(again)
            self.work_replan_btn = again

    def _fill_today_rows(self, now: datetime, listed: set) -> None:
        """Today only: Work's button on a row of its own when Work isn't listed under Now or Next (it's on Work's
        own row there). No time in the gutter: it's about now."""
        rows = []
        if self._work_step is not None and self._work_step[1].id not in listed:
            work = self._work_step[1]
            row = Adw.ActionRow(title=GLib.markup_escape_text(self.title_for(work)))
            self._work_button(row)
            rows.append((None, row))
        if rows:
            self._add_blocks(self._group("today_rows", ""), rows)

    def _work(self, kind: str, replan: bool = False) -> None:
        from thirties_core.astronomy import get_current_time
        from thirties_core.day_actions import WORK_END, work_call
        if self.run_tool is None:
            return
        now = get_current_time(self._tz)
        result = self.run_tool(*work_call(kind, now)) or ""
        if result.startswith(NOT_DONE):
            return
        if replan and kind == WORK_END:
            if self.on_replan is not None:
                try:
                    self.on_replan(work_ended=now)
                except TypeError:
                    self.on_replan()
        else:
            self.on_work_times(result)

    def _fill_not_yours(self, theirs: List[EventSpan], today: bool) -> None:
        """Someone else's events (not_yours.py), always last: each can be hidden for today, or marked not mine for
        every time it comes up. Never the actions of the user's own items."""
        if today and self.read_tool is not None:  # minus those hidden for today
            try:
                ids = {row[2:] for row in (self.read_tool("not_yours_today", {}) or "").splitlines()
                       if row.startswith("- ")}
                theirs = [s for s in theirs if s.id in ids]
            except Exception:
                pass
        if not theirs:
            return
        group = self._group("not_yours", NOT_YOURS_TITLE)
        try:
            shown = bool(self.show_theirs())
        except Exception:
            shown = True
        switch = Gtk.Switch(active=shown, valign=Gtk.Align.CENTER, tooltip_text=NOT_YOURS_SWITCH)
        switch.update_property([Gtk.AccessibleProperty.LABEL], [NOT_YOURS_SWITCH])
        switch.connect("notify::active", lambda sw, _p: self._show_theirs(sw.get_active()))
        group.set_header_suffix(switch)
        self.not_yours_switch = switch
        if not shown:  # one quiet line, and the way back
            count = len(theirs)
            row = Adw.ActionRow(title=f"{count} hidden" if count != 1 else "1 hidden")
            row.add_css_class("dim-label")
            show = Gtk.Button(label=NOT_YOURS_SHOW, valign=Gtk.Align.CENTER)
            show.add_css_class("flat")
            show.connect("clicked", lambda _b: self._show_theirs(True))
            row.add_suffix(show)
            group.add(row)
            self.not_yours_hidden_row = row
            return
        entries = []
        for s in sorted(theirs, key=lambda s: s.start_dt):
            # the Agenda's row pattern: the time in the left column; whose and until when, quietly, under the title;
            # the three choices in one menu, so the title keeps its room at phone width
            row = Adw.ActionRow(title=GLib.markup_escape_text(self.title_for(s)),
                                subtitle=GLib.markup_escape_text(", ".join(
                                    x for x in (s.whose, f"until {short_clock(s.end_dt)}") if x)))
            row.add_css_class("dim-label")
            menu = Gtk.MenuButton(icon_name="view-more-symbolic", valign=Gtk.Align.CENTER,
                                  tooltip_text=NOT_YOURS_MENU)
            menu.add_css_class("flat")
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=6, margin_bottom=6,
                          margin_start=6, margin_end=6)
            pop = Gtk.Popover(child=box)
            choices = ([(NOT_YOURS_HIDE, "hide_for_today", {"event": s.id})] if today else []) + [
                (NOT_YOURS_NOT_MINE, "resolve_calendar_event", {"event": s.id, "attend": False, "series": True}),
                (NOT_YOURS_MINE, "resolve_calendar_event", {"event": s.id, "attend": True, "series": True})]
            buttons = []
            for label, tool, args in choices:
                b = Gtk.Button(label=label)
                b.add_css_class("flat")
                b.get_child().set_xalign(0)
                b.connect("clicked", lambda _b, t=tool, a=args, p=pop: (p.popdown(), self._not_yours(t, a)))
                box.append(b)
                buttons.append(b)
            menu.set_popover(pop)
            row.add_suffix(menu)
            entries.append((s.start_dt, row))
            self.not_yours_rows[s.id] = buttons
        self._add_blocks(group, entries)

    def _show_theirs(self, on: bool) -> None:
        try:
            if bool(self.show_theirs()) == on:
                return
        except Exception:
            pass
        GLib.idle_add(lambda: self.set_show_theirs(on) and False)  # it redraws this page: not inside the handler

    def _not_yours(self, tool: str, args: Dict[str, Any]) -> None:
        if self.run_tool is not None:
            self.run_tool(tool, args)

    def _fill_if_time(self) -> None:
        """Today's things with no time, because the user asked or the day was full (if_time.py): each can be done,
        scheduled through the assistant, or put off (tomorrow, later this week, or skipped for today)."""
        if self.read_tool is None:
            return
        try:
            out = self.read_tool("if_there_is_time_items", {}) or ""
        except Exception:
            return
        items = [line[2:] for line in out.splitlines() if line.startswith("- ")]
        if not items:
            return
        group = self._group("if_time", IF_TIME_TITLE)
        self.if_time_rows = {}
        for title in items:
            row = Adw.ActionRow(title=GLib.markup_escape_text(title))
            done, schedule, later, box = untimed_actions(title, IF_TIME_CHOICES, self._if_time)
            for w in (done, schedule, later):
                row.add_suffix(w)
            group.add(row)
            self.if_time_rows[title] = (done, schedule, later, box)

    def _if_time(self, title: str, action: str) -> None:
        if action == "schedule":
            if self.on_schedule_item is not None:
                self.on_schedule_item(title)
            elif self.on_notice is not None:
                self.on_notice("Unable to schedule: assistant unavailable.")
            return
        if self.run_tool is not None:
            self.run_tool("if_there_is_time", {"item": title, "action": action})

    def _fill_drafts(self, plan: DayPlan) -> None:
        """A later day's draft, pencilled in: light and slanted, at its drafted times, with nothing to tick. It's
        not the plan: it firms up that morning."""
        if self.drafts is None:
            return
        try:
            drafts = self.drafts(plan) or []
        except Exception:
            return
        entries = []
        from thirties_core.clock import format_duration
        for d in drafts:
            try:
                start = datetime.fromisoformat(str(d["start"]))
            except (KeyError, TypeError, ValueError):
                continue
            row = Adw.ActionRow(title=f"<i>{GLib.markup_escape_text(self.title_for(_draft_span(d, start)))}</i>",
                                subtitle=format_duration(int(d.get("minutes") or 30)))
            row.add_css_class("pencilled")
            entries.append((thirty_of(start), row))
        if entries:
            group = self._group("drafts", DRAFT_TITLE)
            self._add_blocks(group, entries)
            for box in _children(group):
                if hasattr(box, "when_text"):
                    box.add_css_class("pencilled")

    def _fill(self, group: Adw.PreferencesGroup, spans: List[EventSpan], now: Optional[datetime],
              current: bool = False, behind: bool = False, ahead: bool = False) -> None:
        """A card per block, its time once in a gutter on the left (the user's pick, 10-31: the Next section
        read as one block, not separate items); items you can mark (now, behind, or next: done early) get ✓ and ✗."""
        markable = current or behind or ahead
        entries = []
        marks: Dict[datetime, List[tuple]] = {}  # per card: (span, finished-now, row) for what has ✓ and ✗

        def when(s: EventSpan) -> datetime:
            """Under Now, a block's item still going from an earlier half hour is in this one: a time that's over never
            shows both here and under Not marked yet."""
            at = self._when(s)
            return max(at, thirty_of(now)) if current and not self._at_clock_time(s) else at

        for s in sorted(spans, key=lambda s: (when(s), s.start_dt)):
            row = self._item_row(s)
            from thirties_core.others_events import marker  # whose calendar it's on (others_events.py)
            if s.tentative:
                row.set_subtitle("invite, not answered yet" + (f", on {s.whose}" if s.whose else ""))
            elif s.shown_only:
                row.set_subtitle(marker(s) or "not yours (shown only)")
                row.add_css_class("dim-label")
            elif s.shared and s.whose:
                row.set_subtitle(marker(s))
            if (current or ahead) and self._work_step is not None and s.id == self._work_step[1].id \
                    and self.work_btn is None:
                self._work_button(row)
            slot = when(s)
            if markable and _markable(s):
                # done now: it finished at the click; done early (ahead): Thirties picks the times, on blocks (soak 3);
                # a calendar event happened at its calendar time
                finished_now = now if current and _flexible(s) else None
                pair = [self._outcome_button(s, "done", finished_now),
                        self._outcome_button(s, "skipped", None)]  # now is a block: skip one of it too
                # ✓ then ✗ on every row: a row that opens puts each new suffix before the last
                for button in reversed(pair) if isinstance(row, Adw.ExpanderRow) else pair:
                    row.add_suffix(button)
                marks.setdefault(slot, []).append((s, finished_now, row))
            entries.append((slot, row))
        headers = {}
        for slot, card in marks.items():
            if len(card) < 2:
                continue
            headers[slot] = self._block_header(card)
            if any(isinstance(row, Adw.ExpanderRow) for _s, _f, row in card):
                for _s, _f, row in card:  # rows that don't open keep the arrow's room, so the buttons line up
                    if not isinstance(row, Adw.ExpanderRow):
                        row.add_suffix(self._arrow_room())
        self._add_blocks(group, entries, headers)
        if not spans:
            group.add(Adw.ActionRow(title="Nothing"))

    def _item_row(self, s: EventSpan):
        """An item's row: its short title; with a long description, a row that expands to show it (11-06)."""
        title = GLib.markup_escape_text(self.title_for(s))
        description = self.describe(s)
        if not description:
            return Adw.ActionRow(title=title)
        row = Adw.ExpanderRow(title=title)
        detail = Adw.ActionRow(title=GLib.markup_escape_text(description))
        detail.add_css_class("dim-label")
        try:
            detail.set_title_lines(0)  # wraps: the whole description
        except AttributeError:
            pass
        row.add_row(detail)
        return row

    @staticmethod
    def _arrow_room() -> Gtk.Widget:
        """Empty room as wide as the arrow of a row that opens."""
        room = Gtk.Image(icon_name="adw-expander-arrow-symbolic", margin_start=3)
        room.set_opacity(0)
        return room

    def _block_header(self, marks: List[tuple]) -> Gtk.ListBoxRow:
        """The slim row on top of a card with several items to mark: how many (and the routine, when they're all
        its steps), with ✓ and ✗ for the lot, in line with each row's own. Only this card's items."""
        names = set()
        for span, _finished, _row in marks:
            try:
                names.add(self.routine_of(span))
            except Exception:
                names.add(None)
        routine = names.pop() if len(names) == 1 else None
        line = Gtk.Box(spacing=6, margin_start=12, margin_end=12)  # a row's own margins and spacing
        label = Gtk.Label(label=f"{routine} · all {len(marks)}" if routine else f"All {len(marks)}", xalign=0,
                          hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        label.add_css_class("caption-heading")
        label.add_css_class("dim-label")
        line.append(label)
        buttons = []
        for status, icon, tip in (("done", "object-select-symbolic", ALL_DONE_TIP),
                                  ("skipped", "window-close-symbolic", SKIP_ALL_TIP)):
            button = Gtk.Button(icon_name=icon, valign=Gtk.Align.CENTER, tooltip_text=tip)
            button.add_css_class("flat")
            button.add_css_class("circular")
            button.update_property([Gtk.AccessibleProperty.LABEL], [tip])
            button.connect("clicked", lambda _b, st=status: self._mark_all(marks, st))
            line.append(button)
            buttons.append(button)
        if any(isinstance(row, Adw.ExpanderRow) for _s, _f, row in marks):
            line.append(self._arrow_room())
        header = Gtk.ListBoxRow(child=line, activatable=False, selectable=False)
        header.add_css_class("agenda-block-header")
        header.label, header.buttons = label, buttons  # read by the tests
        return header

    def _mark_all(self, marks: List[tuple], status: str) -> None:
        calls = [("log_outcome", self._outcome_args(span, status, finished if status == "done" else None))
                 for span, finished, _row in marks]
        if self.run_tools is not None:
            self.run_tools(calls)
        elif self.run_tool:
            for name, args in calls:
                self.run_tool(name, args)

    def _add_blocks(self, group: Adw.PreferencesGroup, entries: List[tuple],
                    headers: Optional[Dict[datetime, Gtk.ListBoxRow]] = None) -> None:
        """(time, row) pairs, in order, as one card per time with the time in the gutter. ``headers`` gives a
        card its header row."""
        blocks: List[tuple] = []
        for when, row in entries:
            if blocks and blocks[-1][0] == when:
                blocks[-1][1].append(row)
            else:
                blocks.append((when, [row]))
        for when, rows in blocks:
            box = Gtk.Box(spacing=10, margin_bottom=6)
            box.add_css_class("agenda-block")
            label = Gtk.Label(label=short_clock(when) if when else "", xalign=1, yalign=0, margin_top=15)
            label.set_size_request(GUTTER, -1)
            label.add_css_class("caption-heading")
            label.add_css_class("dim-label")
            box.append(label)
            card = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, hexpand=True)
            card.add_css_class("boxed-list")
            header = (headers or {}).get(when)
            if header is not None:
                card.append(header)
            for row in rows:
                card.append(row)
            box.append(card)
            box.when_text, box.rows, box.header = label.get_label(), rows, header  # read by the tests
            group.add(box)

    def _fill_done(self, spans: List[EventSpan]) -> None:
        done = [s for s in spans if s.status not in (SpanStatus.PLANNED, SpanStatus.UNKNOWN) and _markable(s)]
        if not done:
            return
        group = self._group("done", "Done today")
        entries = []
        for s in sorted(done, key=lambda s: (self._done_when(s), getattr(s, "actual_end", None) or s.end_dt)):
            note = ""
            if s.status == SpanStatus.SKIPPED:
                note = "skipped"
            elif s.status == SpanStatus.PARTIAL:
                note = "partly"
            elif self._ongoing(s):  # a session: the thing itself carries on (B2)
                note = "worked on"
            row = self._item_row(s)
            row.set_subtitle(note)
            row.add_css_class("dim-label")
            entries.append((self._done_when(s), row))
        self._add_blocks(group, entries)

    def _done_when(self, span: EventSpan) -> datetime:
        """Where a done item shows: external calendar or explicit exact-time exceptions as recorded,
        everything else on its half-hour block."""
        try:
            fixed = bool(self.fixed(span))
        except Exception:
            fixed = span.source == "calendar" or span.category == SpanCategory.CALENDAR
        from thirties_core.shown_times import done_when
        if fixed:
            return done_when(span)
        end = getattr(span, "actual_end", None)
        if end is None or span.status == SpanStatus.SKIPPED or getattr(span, "time_source", "") == "planned":
            return thirty_of(getattr(span, "actual_start", None) or span.start_dt)
        return thirty_of(end - timedelta(minutes=1))

    def _when(self, span: EventSpan) -> datetime:
        """Where an item shows: an external calendar event, or one marked exact, at its own start; everything else on its
        half-hour block."""
        return span.start_dt if self._at_clock_time(span) else thirty_of(span.start_dt)

    def _at_clock_time(self, span: EventSpan) -> bool:
        try:
            return bool(self.fixed(span))
        except Exception:
            return span.source == "calendar" or span.category == SpanCategory.CALENDAR

    def _ongoing(self, span: EventSpan) -> bool:
        try:
            return bool(self.ongoing(span))
        except Exception:
            return False

    def _outcome_button(self, span: EventSpan, status: str, finished_now: Optional[datetime]) -> Gtk.Button:
        done = status == "done"
        button = Gtk.Button(icon_name="object-select-symbolic" if done else "window-close-symbolic",
                            valign=Gtk.Align.CENTER, tooltip_text=f"Mark {span.title} {'done' if done else 'skipped'}")
        button.add_css_class("flat")
        button.add_css_class("circular")
        def clicked(_b):
            args = self._outcome_args(span, status, finished_now)
            if self.run_tool:
                self.run_tool("log_outcome", args)
        button.connect("clicked", clicked)
        return button

    @staticmethod
    def _outcome_args(span: EventSpan, status: str, finished_now: Optional[datetime]) -> Dict[str, Any]:
        args = {"event": span.id, "status": status}
        if finished_now is not None:  # it's happening now: it finished at the click
            from thirties_core.astronomy import get_current_time
            args["finished"] = format_clock(get_current_time(span.start_dt.tzinfo))
        return args

    def _on_replan(self, _btn) -> None:
        if self.on_replan is not None:
            self.on_replan()
