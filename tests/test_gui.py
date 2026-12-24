"""Headless checks of the GTK desktop client's widgets.

Run them with ``python3 tests/headless.py``, which gives them a private headless session; anywhere else (or
when GTK 4 / libadwaita is unavailable) they're skipped, never shown on the user's desktop. The client package
is imported as ``thirties`` (as installed by meson) through a temporary symlink
to ``src/``.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
import time
import unittest
import unittest.mock
from datetime import date, timedelta
from pathlib import Path

from tests.fixtures import DAY, at, event, make_scheduler
from thirties_core.clock import format_clock
from thirties_core.astronomy import set_debug_time
from thirties_core.conversation import ConversationManager
from thirties_core.inference import MockInferenceEngine
from thirties_core.models import EventSpan, SpanCategory

SRC = Path(__file__).resolve().parent.parent / "src"


def isolated() -> bool:
    """Only in a private headless session (tests/headless.py): GTK on the user's own desktop can start and then
    unmount their document portal, breaking every Flatpak app."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    return os.environ.get("THIRTIES_HEADLESS") == "1" and bool(runtime) and \
        not runtime.rstrip("/").startswith("/run/user/")


def _load_gtk():
    if not isolated():
        return None
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Gdk, GLib, Gtk
    except (ImportError, ValueError):
        return None
    if not Gtk.init_check() or Gdk.Display.get_default() is None:
        return None
    from gi.repository import Adw
    Adw.init()
    return Adw, GLib, Gtk


GTK = _load_gtk()
if GTK:
    Adw, GLib, Gtk = GTK
    _pkg_dir = tempfile.mkdtemp(prefix="thirties_gui_pkg_")
    os.symlink(SRC, os.path.join(_pkg_dir, "thirties"))
    atexit.register(shutil.rmtree, _pkg_dir, True)
    sys.path.insert(0, _pkg_dir)
    from thirties.views.chat_panel import ChatPanel, persist_conversation
    from thirties.views.day_view import DayView
    from thirties.views.profile_dialog import ProfileMemoryDialog
    from thirties.views import settings_rows
    from thirties.views.preferences import PreferencesDialog
    from thirties.views.setup import SetupWindow
    from thirties.views.timeline import DayCanvas, PlanHerePopover, TimelinePage


def _span(sched, sid, title, start, end, category=SpanCategory.ACTIVITY):
    sched.state_db.upsert_span(EventSpan(sid, title, at(start), at(end), category))


def _iterate_until(predicate, timeout=5.0):
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        ctx.iteration(False)
        time.sleep(0.01)
    while ctx.pending():
        ctx.iteration(False)
    return predicate()


def _blocks(group):
    """The Agenda's blocks under a group: (the gutter's time, [titles])."""
    out = []

    def walk(w):
        if hasattr(w, "when_text"):
            out.append((w.when_text, [r.get_title() for r in w.rows]))
            return
        c = w.get_first_child()
        while c is not None:
            walk(c)
            c = c.get_next_sibling()
    walk(group)
    return out


def _rows_of_type(widget, cls):
    """Every widget of a type under a widget, in order."""
    out = [widget] if isinstance(widget, cls) else []
    c = widget.get_first_child()
    while c is not None:
        out += _rows_of_type(c, cls)
        c = c.get_next_sibling()
    return out


def _rows(widget):
    """The Adw.ActionRows under a widget, in order."""
    out = []
    if isinstance(widget, Adw.ActionRow):
        out.append(widget)
    c = widget.get_first_child()
    while c is not None:
        out += _rows(c)
        c = c.get_next_sibling()
    return out


class TestOwnSession(unittest.TestCase):
    def test_gtk_never_starts_outside_a_private_session(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"THIRTIES_HEADLESS": "1", "XDG_RUNTIME_DIR": "/run/user/1000"}):
            self.assertIsNone(_load_gtk())
        with unittest.mock.patch.dict(os.environ, {"THIRTIES_HEADLESS": ""}):
            self.assertIsNone(_load_gtk())

    @unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
    def test_the_display_is_the_sessions_own(self) -> None:
        runtime = Path(os.environ["XDG_RUNTIME_DIR"])
        self.assertFalse(str(runtime).startswith("/run/user/"))
        self.assertEqual(runtime.stat().st_mode & 0o777, 0o700)
        wayland = os.environ.get("WAYLAND_DISPLAY")
        if wayland:  # cage: its socket is in the private runtime dir
            self.assertTrue((runtime / wayland).exists())
        else:  # Xvfb: a display number of its own
            self.assertNotIn(os.environ.get("DISPLAY"), (None, "", ":0", ":1"))


@unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
class DayViewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sched = make_scheduler([event("lunch", "12:00", "12:30", "Lunch with Kim")])
        _span(self.sched, "dinner", "Dinner", "18:00", "19:00")
        _span(self.sched, "audio", "Audiobook", "18:00", "19:00")
        _span(self.sched, "movie", "Movie", "20:00", "21:30")
        _span(self.sched, "research", "Research", "13:00", "14:00", SpanCategory.TASK)
        self.plan, _ = self.sched.build_day_plan(DAY)
        set_debug_time(at("19:10"))

    def tearDown(self) -> None:
        set_debug_time(None)

    def test_now_is_the_whole_block(self) -> None:
        # 10-31: Make bed (11:00) was Now and Shower (11:07), Journal and Brush teeth were Next; Feed the fish (9:00 – 9:06)
        # was past at 9:06. A block is one: all of it is now, and nothing in it is past until it's over.
        from thirties_core.models import EventSpan, SpanCategory
        from thirties.views.agenda import AgendaPage
        plan, _ = self.sched.build_day_plan(DAY)
        plan.spans = [s for s in plan.spans if s.category != SpanCategory.TASK and s.category != SpanCategory.ACTIVITY]
        for i, title in enumerate(("Make bed", "Shower", "Journal", "Brush teeth")):
            plan.spans.append(EventSpan(f"r{i}", title, at("19:00") + timedelta(minutes=7 * i),
                                        at("19:07") + timedelta(minutes=7 * i), SpanCategory.TASK))
        plan.spans.append(EventSpan("late", "Dishes", at("19:30"), at("20:00"), SpanCategory.TASK))
        page = AgendaPage()
        page.refresh(plan, at("19:20"))  # Make bed and Shower are over by the minute, not by the block
        rows = lambda key: [r.get_title() for r in _rows(page.groups[key])] if key in page.groups else []
        self.assertEqual(rows("now"), ["Make bed", "Shower", "Journal", "Brush teeth"])
        self.assertEqual(rows("next")[0], "Dishes")
        self.assertEqual(rows("behind"), ["Lunch with Kim"])  # the calendar lunch at noon, nothing said about it
        self.assertEqual(_blocks(page.groups["now"]), [("7 PM", ["Make bed", "Shower", "Journal", "Brush teeth"])])
        page.refresh(plan, at("19:31"))
        self.assertEqual(rows("behind"), ["Lunch with Kim", "Make bed", "Shower", "Journal", "Brush teeth"])
        self.assertEqual(rows("now"), ["Dishes"])

    def test_a_past_block_is_never_both_not_marked_yet_and_now(self) -> None:
        # A step running over the half hour is still going in this one: it's listed with this block's items, not under
        # the time that's over. A time of its own (a calendar event, or one marked exact) stays as it is.
        from thirties.views.agenda import AgendaPage
        plan, _ = self.sched.build_day_plan(DAY)
        plan.spans = [s for s in plan.spans if s.is_envelope]
        for sid, title, start, end in (("a", "Fill the feeder", "19:00", "19:12"), ("b", "Rake the path", "19:12", "19:24"),
                                       ("c", "Coil the hose", "19:24", "19:36"), ("d", "Shut the greenhouse", "19:36", "20:00")):
            plan.spans.append(EventSpan(sid, title, at(start), at(end), SpanCategory.ACTIVITY))
        page = AgendaPage()
        page.refresh(plan, at("19:40"))
        self.assertEqual(_blocks(page.groups["behind"]), [("7 PM", ["Fill the feeder", "Rake the path"])])
        self.assertEqual(_blocks(page.groups["now"]), [("7:30 PM", ["Coil the hose", "Shut the greenhouse"])])
        page.refresh(plan, at("19:20"))  # its own block: nothing changes
        self.assertEqual(_blocks(page.groups["now"]), [("7 PM", ["Fill the feeder", "Rake the path", "Coil the hose"])])
        next(s for s in plan.spans if s.id == "c").exact_time = True
        page.refresh(plan, at("19:40"))
        self.assertEqual(_blocks(page.groups["now"]), [("7:24 PM", ["Coil the hose"]), ("7:30 PM", ["Shut the greenhouse"])])

    def test_a_calendar_that_couldnt_be_read_is_said_first(self) -> None:
        from thirties.views.agenda import AgendaPage
        plan, _ = self.sched.build_day_plan(DAY)
        plan.calendar_unread = ["Evening classes"]
        page = AgendaPage()
        page.refresh(plan, at("19:20"))
        first = next(iter(page.groups))
        self.assertEqual(first, "calendar_unread")
        self.assertEqual([r.get_title() for r in _rows(page.groups[first])],
                         ["Couldn't read the calendar Evening classes, so its events may be missing."])
        plan.calendar_unread = []
        page.refresh(plan, at("19:20"))
        self.assertNotIn("calendar_unread", page.groups)

    def test_done_today_shows_each_item_when_it_was_done(self) -> None:
        # Done items show on their half-hour block even when ticked to the exact minute; only external calendar
        # events (or explicit exact-time exceptions) keep minute times.
        from thirties.views.agenda import AgendaPage
        from thirties_core.models import SpanStatus
        plan, _ = self.sched.build_day_plan(DAY)
        plan.spans.append(EventSpan("pan", "Pancakes", at("11:00"), at("11:40"), SpanCategory.ACTIVITY,
                                    status=SpanStatus.DONE, actual_start=at("11:00"), actual_end=at("11:40"),
                                    planned_start=at("11:00"), planned_end=at("11:30"), time_source="estimated"))
        plan.spans.append(EventSpan("kite", "Mend the kite", at("15:10"), at("15:40"), SpanCategory.ACTIVITY,
                                    status=SpanStatus.DONE, actual_start=at("15:10"), actual_end=at("15:40"),
                                    time_source="reported"))
        plan.spans.append(EventSpan("socks", "Sort socks", at("09:00"), at("09:30"), SpanCategory.ACTIVITY,
                                    status=SpanStatus.DONE, actual_start=at("09:00"), actual_end=at("09:30"),
                                    time_source="planned"))
        plan.spans.append(EventSpan("w1", "Oil the hinges", at("13:00"), at("13:04"), SpanCategory.TASK,
                                    status=SpanStatus.DONE, actual_start=at("13:00"), actual_end=at("13:04"),
                                    time_source="reported"))
        plan.spans.append(EventSpan("w2", "Label jars", at("13:15"), at("13:26"), SpanCategory.TASK,
                                    status=SpanStatus.DONE, actual_start=at("13:15"), actual_end=at("13:26"),
                                    time_source="reported"))
        plan.spans.append(EventSpan("cal_done", "Clinic visit", at("14:15"), at("14:45"), SpanCategory.CALENDAR,
                                    source="calendar", status=SpanStatus.DONE,
                                    actual_start=at("14:15"), actual_end=at("14:45"), time_source="reported"))
        page = AgendaPage()
        page.refresh(plan, at("19:20"))
        self.assertEqual(page.groups["done"].get_description() or "", "")
        self.assertEqual(
            _blocks(page.groups["done"]),
            [
                ("9 AM", ["Sort socks"]),
                ("11:30 AM", ["Pancakes"]),
                ("1 PM", ["Oil the hinges", "Label jars"]),
                ("2:45 PM", ["Clinic visit"]),
                ("3:30 PM", ["Mend the kite"]),
            ],
        )

    def test_if_theres_time_comes_after_the_timed_items_with_its_actions(self) -> None:
        from thirties.views.agenda import AgendaPage
        plan, _ = self.sched.build_day_plan(DAY)
        calls, scheduled = [], []
        page = AgendaPage(
            run_tool=lambda name, args: calls.append((name, args)) or "ok",
            on_schedule_item=scheduled.append,
        )
        page.read_tool = lambda name, args: "If there's time:\n- Water the ferns\n- Oil the hinges" \
            if name == "if_there_is_time_items" else ""
        page.refresh(plan, at("19:20"))
        keys = list(page.groups)
        self.assertLess(keys.index("next"), keys.index("if_time"))  # after the day's timed items
        self.assertEqual([r.get_title() for r in _rows(page.groups["if_time"])], ["Water the ferns", "Oil the hinges"])
        done, schedule, later, menu = page.if_time_rows["Water the ferns"]
        menu_labels = [w.get_label() for w in _children(menu) if isinstance(w, Gtk.Button)]
        self.assertEqual(menu_labels, ["Tomorrow", "Later this week", "Skip"])
        schedule.emit("clicked")
        menu.get_last_child().emit("clicked")  # Not today → Skip
        self.assertEqual(scheduled, ["Water the ferns"])
        self.assertEqual(calls, [("if_there_is_time", {"item": "Water the ferns", "action": "skip"})])

    def test_if_theres_time_surfaces_on_refresh_without_plan_span_changes(self) -> None:
        # Placing an item under "If there's time" changes Today's note without changing plan spans;
        # DayView.refresh_plan (without force=True) must still redraw Agenda and Timeline.
        from thirties_core import verbs
        from thirties_core.joplin_writeback import JoplinWriter
        from thirties_core.lists import ListCatalog
        from thirties_core.plan_tools import PlanTools
        from thirties_core.assistant_tools import Services
        from tests.fixtures import FakeJoplinAPI

        api = FakeJoplinAPI({"n_today": {"id": "n_today", "title": "Today", "body": ""}})
        joplin = unittest.mock.MagicMock()
        joplin.api_client = api
        joplin.fetch_active_notes.side_effect = lambda: [
            {"id": nid, "title": n.get("title", ""), "source_notebook": "1. Tasks", "body": n["body"]}
            for nid, n in api.notes.items()
        ]
        self.sched.config.joplin.write_back = True
        self.sched.config.joplin.api_token = "tok"
        ListCatalog(self.sched.state_db).set_role("n_today", "today", "Today")
        services = Services.for_db(self.sched.state_db, [], joplin)
        tools = PlanTools(self.plan, [], self.sched, services=services)
        view = DayView()
        view.agenda.read_tool = lambda name, args: tools.execute(name, args)
        view.refresh_plan(self.plan)
        self.assertNotIn("if_time", view.agenda.groups)
        self.assertFalse(view.timeline.untimed_group.get_visible())

        ctx = verbs.VerbContext(
            scheduler=self.sched,
            joplin_engine=joplin,
            writer_factory=lambda: JoplinWriter(self.sched.config, self.sched.state_db, api),
            plan_tools=tools,
            assistant_tools=tools.assistant,
            services=services,
        )
        rep = verbs.run("place", {"title": "Oil the hinges", "when": "if_time", "overlap": "leave"}, ctx)
        self.assertTrue(rep["ok"], rep)
        # Same DayPlan object, unchanged spans, force=False (as window._on_plan_updated calls it)
        view.refresh_plan(self.plan)
        self.assertIn("if_time", view.agenda.groups)
        self.assertEqual([r.get_title() for r in _rows(view.agenda.groups["if_time"])], ["Oil the hinges"])
        self.assertTrue(view.timeline.untimed_group.get_visible())
        self.assertIn("Oil the hinges", view.timeline.untimed_chips)

        # Marking it done removes it from the section on the next non-forced refresh too
        tools.execute("if_there_is_time", {"item": "Oil the hinges", "action": "done"})
        view.refresh_plan(self.plan)
        self.assertNotIn("if_time", view.agenda.groups)
        self.assertFalse(view.timeline.untimed_group.get_visible())

    def test_not_yours_today_has_only_its_own_three_actions(self) -> None:
        from thirties.views.agenda import AgendaPage
        plan, _ = self.sched.build_day_plan(DAY)
        plan.spans.append(EventSpan("cal-c", "Band practice", at("20:00"), at("21:00"), SpanCategory.CALENDAR,
                                    source="calendar", shown_only=True))
        plan.spans.append(EventSpan("cal-h", "Hidden thing", at("20:00"), at("21:00"), SpanCategory.CALENDAR,
                                    source="calendar", shown_only=True))
        calls = []
        page = AgendaPage(run_tool=lambda name, args: calls.append((name, args)) or "ok")
        page.read_tool = lambda name, args: "- cal-c" if name == "not_yours_today" else ""  # cal-h: hidden today
        page.refresh(plan, at("19:20"))
        self.assertEqual([r.get_title() for r in _rows(page.groups["not_yours"])], ["Band practice"])
        self.assertNotIn("Band practice", [r.get_title() for r in _rows(page.groups["next"])])
        hide, not_mine, mine = page.not_yours_rows["cal-c"]
        hide.emit("clicked")
        not_mine.emit("clicked")
        mine.emit("clicked")  # yours too: on the plan, the whole series (others_events.py)
        self.assertEqual(calls, [("hide_for_today", {"event": "cal-c"}),
                                 ("resolve_calendar_event", {"event": "cal-c", "attend": False, "series": True}),
                                 ("resolve_calendar_event", {"event": "cal-c", "attend": True, "series": True})])

    def test_the_day_page_shows_where_the_day_stands(self) -> None:
        from thirties_core.models import SpanStatus
        done = next(s for s in self.plan.spans if s.id == "research")
        done.status, done.actual_start, done.actual_end = SpanStatus.DONE, at("13:15"), at("14:20")
        self.sched.state_db.upsert_span(done)
        plan, _ = self.sched.build_day_plan(DAY)
        calls, replans = [], []
        view = DayView(plan)
        view.set_actions(lambda name, args: calls.append((name, args)) or "ok",
                         on_replan=lambda: replans.append(True))
        groups = view.agenda.groups
        # Work end isn't recorded yet at 7:10 PM, so today_rows ("Finished work") stays visible
        self.assertEqual(list(groups), ["behind", "now", "today_rows", "next", "done"])

        def titles(group):
            rows = []

            def walk(w):
                if isinstance(w, Adw.ActionRow):
                    rows.append(w)
                c = w.get_first_child()
                while c is not None:
                    walk(c)
                    c = c.get_next_sibling()
            walk(group)
            return [(r.get_title(), r.get_subtitle() or "") for r in rows]
        self.assertEqual(titles(groups["now"]), [("Free until 8 PM", "")])
        # the block's start only: no "planned", no range, no ":00" (10-31: the row looked too busy)
        # a card per block, its start once in the gutter (10-31: option B)
        # the calendar lunch, past with nothing said, waits here too (it used to vanish from the day)
        self.assertEqual(_blocks(groups["behind"]), [("12 PM", ["Lunch with Kim"]), ("6 PM", ["Dinner", "Audiobook"])])
        self.assertIn(("8 PM", ["Movie"]), _blocks(groups["next"]))
        self.assertEqual(_blocks(groups["done"]), [("2 PM", ["Research"])])  # when it was done: it ended at 2:20
        early = []

        def find(w):
            if isinstance(w, Gtk.Button) and w.get_tooltip_text() == "Mark Movie done":
                early.append(w)
            c = w.get_first_child()
            while c is not None:
                find(c)
                c = c.get_next_sibling()
        find(groups["next"])
        early[0].emit("clicked")  # done early, from Next
        self.assertEqual(calls[-1][1]["event"], "movie")
        self.assertEqual((calls[-1][0], calls[-1][1]["status"]), ("log_outcome", "done"))
        self.assertNotIn("finished", calls[-1][1])  # done early: Thirties picks the times, on blocks (soak 3)
        view.agenda.replan_btn.emit("clicked")
        self.assertEqual(replans, [True])
        self.assertNotIn("redraw", [name for name, _ in calls])
        self.assertTrue(view.move_to("movie", at("21:00")))
        self.assertEqual(calls[-1], ("update_event", {"event": "movie", "start": "9:00 PM", "alongside": True}))

    def test_replan_routes_through_assistant_turn_and_handles_offline(self) -> None:
        from types import SimpleNamespace
        from thirties.views.agenda import REPLAN_DIRECTIVE, plan_snapshot, replan_done_notice, request_replan

        dispatched, toasts = [], []
        busy = [False]
        manager = SimpleNamespace(
            brain=SimpleNamespace(inference_engine=MockInferenceEngine()),
            brain_name="frontier",
            day_plan=self.plan,
        )
        view = DayView(self.plan)
        view.set_actions(
            lambda *_: "",
            on_replan=lambda: request_replan(
                manager, self.sched.config,
                lambda prompt, pending, done, **kw: dispatched.append((prompt, pending, done, kw)),
                toasts.append,
                is_busy=busy[0],
            ),
        )

        with unittest.mock.patch("thirties_core.agent_demo.for_manager", return_value=False):
            view.agenda.replan_btn.emit("clicked")
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][0], REPLAN_DIRECTIVE)
        self.assertEqual(toasts, [])

        # Confirmation toast summarizes plan diffs deterministically (never raw model text)
        before = plan_snapshot(manager)
        self.assertEqual(replan_done_notice(before, manager), "Schedule kept as is.")
        self.plan.spans.append(EventSpan("r_new", "Sort tools", at("15:00"), at("15:30"), SpanCategory.TASK))
        self.assertEqual(replan_done_notice(before, manager), "Replanned today (1 change).")

        # Busy guard: waits instead of queueing a duplicate replan
        dispatched.clear()
        busy[0] = True
        with unittest.mock.patch("thirties_core.agent_demo.for_manager", return_value=False):
            view.agenda.replan_btn.emit("clicked")
        self.assertEqual(dispatched, [])
        self.assertEqual(toasts[-1], "Wait for the current action to finish.")

        # Unavailable fallback: shows an accurate notice without crashing or dispatching
        busy[0] = False
        toasts.clear()
        manager.brain.inference_engine = SimpleNamespace(is_available=lambda: False)
        with unittest.mock.patch("thirties_core.agent_demo.for_manager", return_value=False), \
                unittest.mock.patch("thirties_core.brains.brain_unavailable_reason",
                                    return_value="no connection right now"):
            view.agenda.replan_btn.emit("clicked")
        self.assertEqual(dispatched, [])
        self.assertEqual(len(toasts), 1)
        self.assertIn("no connection right now", toasts[0])

    def test_work_done_replan_button_records_end_and_dispatches_assistant_replan(self) -> None:
        from types import SimpleNamespace
        from thirties.views.agenda import REPLAN_DIRECTIVE, replan_directive, request_replan
        from thirties_core.plan_tools import PlanTools

        plan, _ = self.sched.build_day_plan(DAY)
        task = EventSpan("late-task", "Pack trail bag", at("16:00"), at("16:30"), SpanCategory.TASK)
        plan.spans.append(task)
        self.sched.state_db.upsert_span(task)
        tools = PlanTools(plan, [], self.sched)
        dispatched, toasts, hooked, calls = [], [], [], []
        manager = SimpleNamespace(
            brain=SimpleNamespace(inference_engine=MockInferenceEngine()),
            brain_name="frontier",
            day_plan=plan,
        )
        set_debug_time(at("16:40"))
        view = DayView(plan)
        view.set_actions(
            lambda name, args: calls.append((name, args)) or tools.execute(name, args),
            on_replan=lambda work_ended=None: request_replan(
                manager, self.sched.config,
                lambda prompt, pending, done, **kw: dispatched.append((prompt, pending, done, kw)),
                toasts.append,
                is_busy=False,
                work_ended=work_ended,
            ),
        )
        view.agenda.on_work_times = hooked.append
        view.refresh_plan(plan, force=True)

        with unittest.mock.patch("thirties_core.agent_demo.for_manager", return_value=False):
            view.agenda.work_replan_btn.emit("clicked")

        self.assertEqual(calls, [("log_day_times", {"work_ended": "4:40 PM"})])
        self.assertEqual(hooked, [])
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][0], replan_directive(at("16:40")))
        self.assertIn("4:40 PM", dispatched[0][0])
        self.assertEqual(replan_directive(), REPLAN_DIRECTIVE)
        # Work end is persisted, and Python did not move any other span
        work = next(s for s in plan.spans if s.category == SpanCategory.WORK)
        self.assertEqual(work.actual_end, at("16:40"))
        still = next(s for s in plan.spans if s.id == "late-task")
        self.assertEqual((still.start_dt, still.end_dt), (at("16:00"), at("16:30")))

    def test_deliver_action_note_sends_summary_without_desktop_popup(self) -> None:
        from types import SimpleNamespace
        from thirties_core.conversation import deliver_action_note

        sent, recorded = [], []
        fake_service = SimpleNamespace(send=lambda text, kind, **kw: sent.append((text, kind, kw)))
        fake_mgr = SimpleNamespace(
            tools=None,
            add_assistant_message=lambda text: recorded.append(text),
        )
        # With background service active: delivers via service.send(kind="action", desktop=False)
        self.assertTrue(deliver_action_note(fake_service, fake_mgr, "Updated afternoon block."))
        self.assertEqual(sent, [("Updated afternoon block.", "action", {"desktop": False})])
        self.assertEqual(recorded, [])

        # Blank or quiet replies are skipped
        sent.clear()
        self.assertFalse(deliver_action_note(fake_service, fake_mgr, "   "))
        self.assertFalse(deliver_action_note(fake_service, fake_mgr, "[quiet]"))
        self.assertEqual(sent, [])

        # Without background service: records directly in today's conversation
        self.assertTrue(deliver_action_note(None, fake_mgr, "Scheduled Oil the hinges."))
        self.assertEqual(recorded, ["Scheduled Oil the hinges."])

    def test_schedule_it_runs_assistant_in_background(self) -> None:
        from types import SimpleNamespace
        from thirties.views.agenda import request_schedule_item, schedule_done_notice, schedule_item_directive
        from thirties_core.plan_tools import PlanTools

        dispatched, toasts, tool_calls = [], [], []
        busy = [False]
        tools = PlanTools(self.plan, [], self.sched)
        manager = SimpleNamespace(
            brain=SimpleNamespace(inference_engine=MockInferenceEngine()),
            brain_name="frontier",
            tools=tools,
        )
        view = DayView()
        view.agenda.read_tool = lambda name, args: "If there's time:\n- Oil the hinges" \
            if name == "if_there_is_time_items" else ""
        view.set_actions(
            lambda name, args: tool_calls.append((name, args)) or "",
            on_schedule_item=lambda title: request_schedule_item(
                title, manager, self.sched.config,
                lambda prompt, pending, done, **kw: dispatched.append((prompt, pending, done, kw)),
                toasts.append,
                is_busy=busy[0],
            ),
        )
        view.refresh_plan(self.plan)

        # Clicking "Schedule it" on Agenda dispatches a silent background directive (never calls Python placer)
        _done, schedule_btn, _later, _menu = view.agenda.if_time_rows["Oil the hinges"]
        with unittest.mock.patch("thirties_core.agent_demo.for_manager", return_value=False):
            schedule_btn.emit("clicked")
        self.assertEqual(tool_calls, [])
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][0], schedule_item_directive("Oil the hinges"))
        self.assertEqual(dispatched[0][3], {"promote_if_time": "Oil the hinges"})
        self.assertEqual(toasts, [])

        # Confirmation toast reads the actual placed time deterministically (never raw model prose)
        tools.execute("add_event", {"title": "Oil the hinges", "start": "9:30 PM", "duration": "30 minutes"})
        self.assertEqual(schedule_done_notice(manager, "Oil the hinges"), 'Scheduled "Oil the hinges" for 9:30 PM.')

        # Clicking "Schedule it" on Timeline's chip uses the same silent background directive
        dispatched.clear()
        chip = view.timeline.untimed_chips["Oil the hinges"]
        self.assertIn("skip", chip.actions)
        self.assertNotIn("drop", chip.actions)
        with unittest.mock.patch("thirties_core.agent_demo.for_manager", return_value=False):
            chip.actions["schedule"].emit("clicked")
        self.assertEqual(tool_calls, [])
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][0], schedule_item_directive("Oil the hinges"))
        self.assertEqual(dispatched[0][3], {"promote_if_time": "Oil the hinges"})

        # Busy guard: waits with notice
        dispatched.clear()
        busy[0] = True
        with unittest.mock.patch("thirties_core.agent_demo.for_manager", return_value=False):
            schedule_btn.emit("clicked")
        self.assertEqual(dispatched, [])
        self.assertEqual(toasts[-1], "Wait for the current action to finish.")

        # Unavailable assistant: shows an accurate notice without calling Python's direct placer
        busy[0] = False
        toasts.clear()
        manager.brain.inference_engine = SimpleNamespace(is_available=lambda: False)
        with unittest.mock.patch("thirties_core.agent_demo.for_manager", return_value=False), \
                unittest.mock.patch("thirties_core.brains.brain_unavailable_reason",
                                    return_value="no connection right now"):
            schedule_btn.emit("clicked")
        self.assertEqual(dispatched, [])
        self.assertEqual(tool_calls, [])
        self.assertEqual(len(toasts), 1)
        self.assertIn("no connection right now", toasts[0])

    def test_agenda_displays_half_hour_blocks_while_keeping_calendar_starts(self) -> None:
        from thirties.views.agenda import AgendaPage
        plan, _ = self.sched.build_day_plan(DAY)
        plan.spans = [s for s in plan.spans if s.category not in (SpanCategory.TASK, SpanCategory.ACTIVITY, SpanCategory.CALENDAR)]
        # Non-round fixed/firm tasks keep exact internal times but display on half-hour blocks
        firm_morning = EventSpan("f1", "Water plants", at("10:45"), at("11:00"), SpanCategory.TASK, is_firm=True)
        short_evening = EventSpan("f2", "Check mail", at("17:00"), at("17:15"), SpanCategory.TASK, is_firm=True)
        second_evening = EventSpan("f3", "Take out bins", at("17:15"), at("17:30"), SpanCategory.TASK, is_firm=True)
        cal_appt = EventSpan("cal1", "Dentist", at("14:45"), at("15:20"), SpanCategory.CALENDAR,
                             source="calendar", is_firm=True)
        plan.spans.extend([firm_morning, cal_appt, short_evening, second_evening])

        page = AgendaPage()
        page.refresh(plan, at("09:10"))
        self.assertEqual(
            _blocks(page.groups["next"])[:3],
            [
                ("10:30 AM", ["Water plants"]),
                ("2:45 PM", ["Dentist"]),
                ("5 PM", ["Check mail", "Take out bins"]),
            ],
        )
        # Internal EventSpan minutes stay untouched
        self.assertEqual(firm_morning.start_dt, at("10:45"))
        self.assertEqual(short_evening.end_dt, at("17:15"))
        self.assertEqual(second_evening.start_dt, at("17:15"))

    def test_agenda_and_day_view_honor_exact_time_exceptions(self) -> None:
        from thirties_core.facts import ItemFacts, SpanFacts
        set_debug_time(at("09:10"))
        plan, _ = self.sched.build_day_plan(DAY)
        plan.spans = [s for s in plan.spans if s.category not in (SpanCategory.TASK, SpanCategory.ACTIVITY, SpanCategory.CALENDAR)]
        errand = EventSpan("e1", "Water plants", at("10:45"), at("11:00"), SpanCategory.TASK)
        train = EventSpan("e2", "Evening train", at("18:15"), at("18:45"), SpanCategory.ACTIVITY)
        plan.spans.extend([errand, train])
        facts = SpanFacts(self.sched.state_db)

        view = DayView()
        view.agenda.fixed = lambda s: (
            s.source == "calendar" or s.category == SpanCategory.CALENDAR or facts.get(s.id).exact_time
        )
        view.refresh_plan(plan)
        self.assertEqual(_blocks(view.agenda.groups["next"])[:2], [("10:30 AM", ["Water plants"]), ("6 PM", ["Evening train"])])

        # Marking exact_time updates DayView on refresh even though span timestamps did not change
        facts.set("e2", ItemFacts(exact_time=True))
        view.refresh_plan(plan)
        self.assertEqual(_blocks(view.agenda.groups["next"])[:2], [("10:30 AM", ["Water plants"]), ("6:15 PM", ["Evening train"])])

        # The mark read with the item is enough by itself
        train.exact_time = True
        plain = DayView()
        plain.refresh_plan(plan)
        self.assertEqual(_blocks(plain.agenda.groups["next"])[:2], [("10:30 AM", ["Water plants"]), ("6:15 PM", ["Evening train"])])

    def test_items_past_their_time_are_not_assumed_done(self) -> None:
        set_debug_time(at("21:40"))
        view = DayView(self.plan)
        calls = []
        view.set_actions(lambda name, args: calls.append((name, args)) or "", None)
        self.assertIn("behind", view.agenda.groups)
        buttons = []
        def walk(w):
            if isinstance(w, Gtk.Button) and (w.get_tooltip_text() or "").startswith("Mark Movie"):
                buttons.append(w)
            c = w.get_first_child()
            while c is not None:
                walk(c)
                c = c.get_next_sibling()
        walk(view.agenda.groups["behind"])
        self.assertEqual([b.get_tooltip_text() for b in buttons], ["Mark Movie done", "Mark Movie skipped"])
        buttons[0].emit("clicked")
        self.assertEqual(calls, [("log_outcome", {"event": "movie", "status": "done"})])

    def test_agenda_skip_and_done_buttons_update_today_parent_checkboxes(self) -> None:
        from unittest.mock import MagicMock
        from tests.fixtures import FakeJoplinAPI
        from thirties_core.assistant_tools import Services
        from thirties_core.lists import ListCatalog
        from thirties_core.plan_tools import PlanTools
        from thirties.views.agenda import AgendaPage

        self.sched.config.joplin.write_back = True
        self.sched.config.joplin.api_token = "tok"
        api = FakeJoplinAPI({
            "n_today": {
                "id": "n_today",
                "title": "Today",
                "body": "- [ ] Evening workshop\n    - [ ] Clear bench\n    - [ ] Oil chisels\n",
            },
            "n_workshop": {
                "id": "n_workshop",
                "title": "Evening workshop",
                "body": "- [ ] Clear bench\n- [ ] Oil chisels\n",
            },
        })
        joplin = MagicMock()
        joplin.api_client = api
        joplin.fetch_active_notes.side_effect = lambda: [dict(v) for v in api.notes.values()]
        cat = ListCatalog(self.sched.state_db)
        cat.set_role("n_today", "today", "Today")
        cat.set_role("n_workshop", "routine", "Evening workshop")
        _span(self.sched, "w1", "Clear bench", "18:00", "18:15", SpanCategory.ACTIVITY)
        _span(self.sched, "w2", "Oil chisels", "18:15", "18:30", SpanCategory.ACTIVITY)
        plan, pending = self.sched.build_day_plan(DAY)
        pt = PlanTools(plan, pending, self.sched, services=Services.for_db(self.sched.state_db, [], joplin))

        page = AgendaPage(run_tool=lambda name, args: pt.execute(name, args))
        set_debug_time(at("19:15"))
        page.refresh(plan, at("19:15"))

        def click(tooltip: str) -> None:
            btn = next(b for b in _rows_of_type(page.groups["behind"], Gtk.Button)
                       if b.get_tooltip_text() == tooltip)
            btn.emit("clicked")

        click("Mark Oil chisels skipped")
        self.assertIn("    - [x] Oil chisels - skipped", api.notes["n_today"]["body"])
        self.assertIn("- [ ] Evening workshop", api.notes["n_today"]["body"])

        click("Mark Clear bench done")
        body = api.notes["n_today"]["body"]
        self.assertIn("    - [x] Clear bench", body)
        self.assertIn("    - [x] Oil chisels - skipped", body)
        self.assertIn("- [x] Evening workshop", body)

    def test_an_item_gone_by_unreported_is_never_under_done(self) -> None:
        # an item whose time passed with nothing said is marked "not reported": it's still to sort out, not done
        from thirties_core.models import SpanStatus
        from thirties.views.agenda import AgendaPage
        plan, _ = self.sched.build_day_plan(DAY)
        research = next(s for s in plan.spans if s.id == "research")
        research.status = SpanStatus.UNKNOWN
        calls = []
        page = AgendaPage(run_tool=lambda name, args: calls.append((name, args)) or "ok")
        page.refresh(plan, at("19:20"))
        rows = lambda key: [r.get_title() for r in _rows(page.groups[key])] if key in page.groups else []
        self.assertNotIn("Research", rows("done"))
        self.assertIn("Research", rows("behind"))
        marks = [b for b in _rows_of_type(page.groups["behind"], Gtk.Button)
                 if (b.get_tooltip_text() or "").startswith("Mark Research")]
        self.assertEqual([b.get_tooltip_text() for b in marks], ["Mark Research done", "Mark Research skipped"])
        marks[0].emit("clicked")
        self.assertEqual(calls[-1], ("log_outcome", {"event": "research", "status": "done"}))
        page.refresh(plan, None)  # looked at as another day: still apart from what was done, and still to sort out
        self.assertNotIn("Research", rows("done"))
        self.assertIn("Research", rows("behind"))
        marks = [b for b in _rows_of_type(page.groups["behind"], Gtk.Button)
                 if (b.get_tooltip_text() or "").startswith("Mark Research")]
        self.assertEqual([b.get_tooltip_text() for b in marks], ["Mark Research done", "Mark Research skipped"])

    @staticmethod
    def action_rows(group):
        rows = []

        def walk(w):
            if isinstance(w, Adw.ActionRow):
                rows.append((w.get_title(), w.get_subtitle() or ""))
            c = w.get_first_child()
            while c is not None:
                walk(c)
                c = c.get_next_sibling()
        walk(group)
        return rows

    def test_moot_ongoing_and_someone_elses_events_display_sensibly(self) -> None:
        from thirties_core.models import SpanStatus
        research = next(s for s in self.plan.spans if s.id == "research")
        research.title, research.status = "Garden app dev", SpanStatus.DONE  # ongoing by its wording: a session
        research.actual_start, research.actual_end = at("13:00"), at("14:00")
        dinner = next(s for s in self.plan.spans if s.id == "dinner")
        dinner.status = SpanStatus.UNKNOWN  # gone moot with nothing said
        self.plan.spans.append(EventSpan("cal-r", "Book group", at("19:00"), at("21:00"), SpanCategory.CALENDAR,
                                         source="calendar", shown_only=True))
        view = DayView(self.plan)  # the timeline drew no card for a moot item before (KeyError)
        done = dict(self.action_rows(view.agenda.groups["done"]))
        self.assertEqual(done["Garden app dev"], "worked on")
        self.assertIn(("1:30 PM", ["Garden app dev"]), _blocks(view.agenda.groups["done"]))  # it ended at 2:00
        self.assertNotIn("Dinner", done)  # not done: it waits under "Not marked yet"
        self.assertIn("Dinner", dict(self.action_rows(view.agenda.groups["behind"])))
        now = self.action_rows(view.agenda.groups["now"])
        self.assertEqual(now, [("Free until 8 PM", "")])  # someone else's event doesn't make the user busy
        blocks = _blocks(view.agenda.groups["now"])  # 11-05: "Free" has a time too (when it began), so rows line up
        self.assertEqual(blocks[0][1], ["Free until 8 PM"])
        self.assertTrue(blocks[0][0])
        self.assertEqual(list(view.agenda.groups)[-1], "not_yours")  # its own section, always last
        self.assertEqual(self.action_rows(view.agenda.groups["not_yours"]), [("Book group", "until 9 PM")])
        self.assertEqual(_blocks(view.agenda.groups["not_yours"]), [("7 PM", ["Book group"])])  # time on the left
        cards = {w.card.span.title: w for w in view.timeline.canvas.cards}
        self.assertEqual(cards["Garden app dev"].card.status, "Worked on")
        self.assertNotIn("<s>", cards["Garden app dev"].title_label.get_label())  # a session isn't struck through
        self.assertEqual(cards["Dinner"].card.status, "Not reported")
        self.assertNotIn("Book group", cards)  # a quiet note where it starts, never a card
        self.assertEqual([lbl.get_text() for lbl, _ in view.timeline.canvas.notes], ["Book group (not yours)"])

    def test_paused_check_ins_show_in_the_agenda_with_resume(self) -> None:
        calls, notices = [], []
        view = DayView()
        view.set_actions(lambda name, args: calls.append((name, args)) or "Check-ins are back on.",
                         on_notice=notices.append)
        view.agenda.paused = lambda: "Check-ins paused until 6:30 AM tomorrow"
        view.agenda.refresh(self.plan, self.plan.day_start.replace(hour=16, minute=9))
        self.assertIn("paused", view.agenda.groups)
        view.agenda.resume_btn.emit("clicked")
        self.assertEqual(calls, [("unmute_checkins", {})])
        self.assertEqual(notices, ["Check-ins are back on."])
        view.agenda.paused = lambda: ""
        view.agenda.refresh(self.plan, self.plan.day_start.replace(hour=16, minute=10))
        self.assertNotIn("paused", view.agenda.groups)

    def test_resume_clears_the_paused_line_at_once(self) -> None:
        # the window's own path: the tool runs, then the same plan is shown again (Resume changes no item)
        set_debug_time(self.plan.day_start.replace(hour=16, minute=9))
        self.addCleanup(set_debug_time, None)
        state = {"paused": True}
        view = DayView()

        def run_tool(name, args):
            if name == "unmute_checkins":
                state["paused"] = False
            view.refresh_plan(self.plan)
            return "Check-ins are back on."
        view.set_actions(run_tool)
        view.agenda.paused = lambda: "Check-ins paused until 6:30 AM tomorrow" if state["paused"] else ""
        view.refresh_plan(self.plan)
        self.assertIn("paused", view.agenda.groups)
        view.agenda.resume_btn.emit("clicked")
        self.assertNotIn("paused", view.agenda.groups)

    def test_before_today_offers_once_to_put_old_drops_back(self) -> None:
        calls = []
        view = DayView()
        view.set_actions(lambda name, args: calls.append((name, args)) or "Put Old thing back on its list.")
        view.before.rows_provider = lambda: {"keep": [], "drop": [], "archive": [], "restore": ["Old thing", "Kite"]}
        view.refresh_plan(self.plan)
        group = view.before.groups["restore"]
        self.assertEqual((group.get_title(), group.get_description() or ""), ("Taken off your lists earlier", ""))
        view.before.buttons[("restore", "Old thing", "put_back")].emit("clicked")
        view.before.buttons[("restore", "Kite", "leave")].emit("clicked")
        view.before.buttons[("restore", "leave_all")].emit("clicked")
        self.assertEqual(calls, [("restore_old_drops", {"put_back": True, "item": "Old thing"}),
                                 ("restore_old_drops", {"put_back": False, "item": "Kite"}),
                                 ("restore_old_drops", {"put_back": False})])

    def test_before_today_asks_once_about_what_keeps_being_missed(self) -> None:
        calls = []
        view = DayView()
        view.set_actions(lambda name, args: calls.append((name, args)) or "Re-pot the fern: parked for later.")
        view.before.rows_provider = lambda: {"keep": [], "drop": [], "archive": [],
                                             "ask": [{"title": "Re-pot the fern", "why": "missed 3 days running"}]}
        view.refresh_plan(self.plan)
        self.assertIn("ask", view.before.groups)
        self.assertEqual(view.before.groups["ask"].get_description() or "", "")
        labels = [view.before.buttons[("still", "Re-pot the fern", c)].get_label() for c in ("keep", "park", "drop")]
        self.assertEqual(labels, ["Keep for this week", "Park for later", "Drop"])
        view.before.buttons[("still", "Re-pot the fern", "park")].emit("clicked")
        self.assertEqual(calls, [("still_want", {"item": "Re-pot the fern", "choice": "park"})])

    def test_before_today_beside_today_with_the_same_actions_as_the_chat(self) -> None:
        # Uniform active leftover rows: [Accept | Decide]  [Done | Drop] in two linked pill pairs,
        # plus Archive by day (Undrop).
        calls, decide_today = [], []
        rows = {"keep": [{"title": "Birthday cards", "when": "this week", "at": None, "why": "a week old"},
                         {"title": "Return library books", "when": "today", "at": self.plan.day_start.replace(hour=16),
                          "why": "it was due yesterday"}],
                "drop": [{"title": "Watch the comet", "when": "next week", "at": None, "why": "the night is gone"}],
                "archive": [("2026-10-14", [{"title": "Old thing", "when": "", "at": None, "why": "moot"}])]}
        view = DayView()
        view.set_today(DAY)
        view.set_actions(lambda name, args: calls.append((name, args)) or "ok",
                         on_decide_today=decide_today.append)
        view.before.rows_provider = lambda: rows
        view.refresh_plan(self.plan)
        self.assertEqual(view.agenda_stack.get_visible_child_name(), "today")
        self.assertNotIn("pencilled", view.agenda.groups)  # gone from Today (11-06)
        self.assertEqual(_blocks(view.before.groups["keep"]), [("this week", ["Birthday cards"]), ("4 PM", ["Return library books"])])
        self.assertEqual(_blocks(view.before.groups["drop"]), [("next week", ["Watch the comet"])])
        self.assertEqual(view.before.groups["keep"].get_description() or "", "")
        self.assertEqual(view.before.groups["archive"].get_description() or "", "")
        # Both Keep and Drop rows share the exact four actions in two linked pills
        for title in ("Birthday cards", "Watch the comet"):
            self.assertEqual({a for t, a in view.before.buttons if t == title}, {"accept", "decide", "done", "drop"})
            accept_btn = view.before.buttons[(title, "accept")]
            decide_btn = view.before.buttons[(title, "decide")]
            done_btn = view.before.buttons[(title, "done")]
            drop_btn = view.before.buttons[(title, "drop")]
            self.assertIs(accept_btn.get_parent(), decide_btn.get_parent())
            self.assertIs(done_btn.get_parent(), drop_btn.get_parent())
            self.assertIsNot(accept_btn.get_parent(), done_btn.get_parent())
            self.assertTrue(accept_btn.get_parent().has_css_class("linked"))
            self.assertTrue(done_btn.get_parent().has_css_class("linked"))
        # Decide presets: Tomorrow / Later this week / Next week call leftover_action(keep, when=...)
        view.before.decide_menus["Watch the comet"]["presets"]["tomorrow"].emit("clicked")
        view.before.decide_menus["Birthday cards"]["presets"]["later this week"].emit("clicked")
        view.before.decide_menus["Birthday cards"]["presets"]["next week"].emit("clicked")
        # Decide -> Today invokes silent background scheduling callback
        view.before.decide_menus["Birthday cards"]["presets"]["today"].emit("clicked")
        # Pick a day… opens the calendar; picking a future date calls leftover_action(keep, when=YYYY-MM-DD)
        menu = view.before.decide_menus["Birthday cards"]
        menu["pick_day"].emit("clicked")
        self.assertEqual(menu["stack"].get_visible_child_name(), "calendar")
        menu["calendar"].select_day(GLib.DateTime.new_local(2026, 10, 22, 0, 0, 0))
        # Archive row still exposes Undrop
        view.before.buttons[("Old thing", "undrop")].emit("clicked")
        self.assertEqual(decide_today, ["Birthday cards"])
        self.assertEqual(calls, [("leftover_action", {"item": "Watch the comet", "action": "keep", "when": "tomorrow"}),
                                 ("leftover_action", {"item": "Birthday cards", "action": "keep", "when": "later this week"}),
                                 ("leftover_action", {"item": "Birthday cards", "action": "keep", "when": "next week"}),
                                 ("leftover_action", {"item": "Birthday cards", "action": "keep", "when": "2026-10-22"}),
                                 ("leftover_action", {"item": "Old thing", "action": "undrop"})])

    def test_before_today_decide_today_runs_silently_without_opening_chat(self) -> None:
        from thirties.views.before_today import request_decide_today
        from thirties_core.config import ThirtiesConfig

        class FakeManager:
            brain_name = "frontier"
            day_plan = self.plan
            tools = None

            class brain:
                class inference_engine:
                    @staticmethod
                    def is_available() -> bool:
                        return True

        dispatched, notices = [], []
        ok = request_decide_today(
            "Varnish desk",
            FakeManager(),
            ThirtiesConfig(),
            lambda instr, pending, done, **kw: dispatched.append((instr, pending, done, kw)),
            notices.append,
        )
        self.assertTrue(ok)
        self.assertEqual(len(dispatched), 1)
        instr, pending, _done, kw = dispatched[0]
        self.assertIn("Varnish desk", instr)
        self.assertEqual(pending, 'Scheduling "Varnish desk"…')
        self.assertEqual(kw.get("settle_leftover"), "Varnish desk")
        self.assertEqual(notices, [])

    def test_before_today_accept_on_unplaced_today_proposal_triggers_decide_today(self) -> None:
        calls, decide_today = [], []
        rows = {"keep": [{"title": "File permit renewal", "when": "today", "at": None,
                          "why": "calendar full"}],
                "drop": [], "archive": []}
        view = DayView()
        view.set_today(DAY)
        view.set_actions(lambda name, args: calls.append((name, args)) or "ok",
                         on_decide_today=decide_today.append)
        view.before.rows_provider = lambda: rows
        view.refresh_plan(self.plan)
        view.before.buttons[("File permit renewal", "accept")].emit("clicked")
        self.assertEqual(decide_today, ["File permit renewal"])
        self.assertEqual(calls, [])

    def test_agenda_shows_plan_today_button_until_planned_and_runs_silently(self) -> None:
        from thirties.views.agenda import PLAN_TODAY_DIRECTIVE, request_plan_today
        from thirties_core.config import ThirtiesConfig

        state = {"planned": False}
        triggered = []
        view = DayView()
        view.set_today(DAY)
        view.set_actions(lambda name, args: "", on_plan_today=lambda: triggered.append(True))
        view.agenda.day_planned = lambda: state["planned"]
        view.refresh_plan(self.plan)
        self.assertIn("plan_today", view.agenda.groups)
        self.assertIsNotNone(view.agenda.plan_today_btn)
        self.assertEqual(view.agenda.plan_today_btn.get_label(), "Plan today")
        self.assertIsNone(view.agenda.groups["now"].get_header_suffix())
        view.agenda.plan_today_btn.emit("clicked")
        self.assertEqual(triggered, [True])

        # Once planned, a non-forced refresh removes the Plan today banner and restores Replan
        state["planned"] = True
        view.refresh_plan(self.plan)
        self.assertNotIn("plan_today", view.agenda.groups)
        self.assertIsNone(view.agenda.plan_today_btn)
        self.assertIs(view.agenda.groups["now"].get_header_suffix(), view.agenda.replan_btn)

        # request_plan_today dispatches a silent background directive with morning_build=True
        class FakeManager:
            brain_name = "frontier"
            day_plan = self.plan

            class brain:
                class inference_engine:
                    @staticmethod
                    def is_available() -> bool:
                        return True

        dispatched, notices = [], []
        ok = request_plan_today(
            FakeManager(),
            ThirtiesConfig(),
            lambda instr, pending, done, **kw: dispatched.append((instr, pending, done, kw)),
            notices.append,
        )
        self.assertTrue(ok)
        self.assertEqual(len(dispatched), 1)
        instr, pending, _done, kw = dispatched[0]
        self.assertEqual(instr, PLAN_TODAY_DIRECTIVE)
        self.assertEqual(pending, "Planning today…")
        self.assertTrue(kw.get("morning_build"))
        self.assertEqual(notices, [])

    def test_agenda_does_not_show_routines_section(self) -> None:
        calls = []
        view = DayView()
        view.set_actions(lambda name, args: calls.append((name, args)) or "")
        view.refresh_plan(self.plan)
        self.assertNotIn("routines", view.agenda.groups)
        # Future day also has no separate Routines section on Agenda
        future_plan, _ = self.sched.build_day_plan(DAY + timedelta(days=1))
        view.refresh_plan(future_plan)
        self.assertNotIn("routines", view.agenda.groups)


@unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
class TimelineTests(unittest.TestCase):
    """The Timeline page (views/timeline.py): Day and Week tabs over thirties_core/timeline_layout.py."""

    def setUp(self) -> None:
        self.sched = make_scheduler([event("lunch", "12:00", "12:30", "Lunch with Kim")])
        _span(self.sched, "dinner", "Dinner", "18:00", "19:00")
        _span(self.sched, "audio", "Audiobook", "18:00", "19:00")
        _span(self.sched, "movie", "Movie", "20:00", "21:30")
        _span(self.sched, "research", "Research", "13:00", "14:00", SpanCategory.TASK)
        self.plan, _ = self.sched.build_day_plan(DAY)
        set_debug_time(at("19:10"))
        self.calls = []
        self.view = DayView()
        self.view.set_actions(lambda name, args: self.calls.append((name, args)) or "", None)
        self.view.refresh_plan(self.plan)
        self.page = self.view.timeline

    def tearDown(self) -> None:
        set_debug_time(None)

    def cards(self):
        return {w.card.span.title: w for w in self.page.canvas.cards}

    def test_it_builds_a_slot_per_thirty_of_the_waking_day(self) -> None:
        from thirties.views import timeline
        self.assertEqual(self.view.stack.get_visible_child_name(), "day")  # the Agenda stays the first page
        self.assertIsNotNone(self.view.stack.get_child_by_name("timeline"))
        self.assertEqual(len(self.page.layout.slots), 32)  # 7 AM to 11 PM, no clock times anywhere
        height = self.page.canvas.measure(Gtk.Orientation.VERTICAL, -1)[0]
        self.assertEqual(height, timeline.TOP * 2 + 32 * timeline.PITCH + timeline.NIGHT_H)  # and the folded night
        self.assertEqual(set(self.cards()), {"Lunch with Kim", "Research", "Dinner", "Audiobook", "Movie"})
        self.assertIn("8:00 PM – 9:30 PM", self.cards()["Movie"].get_tooltip_text())  # real times on hover
        win = Gtk.Window(child=self.view, default_width=800, default_height=700)
        self.view.stack.set_visible_child_name("timeline")
        win.present()
        self.assertTrue(_iterate_until(lambda: self.page.canvas.get_width() > 0))
        movie = self.cards()["Movie"]
        self.assertEqual(movie.get_allocated_height(), 3 * timeline.PITCH - timeline.GAP)  # three thirties
        dinner, audio = self.cards()["Dinner"], self.cards()["Audiobook"]
        self.assertAlmostEqual(dinner.get_allocated_width(), audio.get_allocated_width(), delta=1)  # side by side
        win.destroy()

    def test_free_stretches_are_from_now_and_never_inside_work(self) -> None:
        free = [(f.start, f.end) for _b, f in self.page.canvas.frees if f.kind == "free"]
        self.assertEqual(free, [(at("19:00"), at("20:00")), (at("21:30"), at("23:00"))])
        set_debug_time(at("06:00"))  # before the day starts: all of it
        view = DayView(self.plan)
        frees = [f for _b, f in view.timeline.canvas.frees if f.kind == "free"]
        self.assertTrue(frees)
        self.assertFalse(any(f.start < at("16:00") and f.end > at("08:30") for f in frees))
        self.assertTrue(all(s.work for s in view.timeline.layout.slots[3:18]))  # Work is hatched slots

    def test_the_night_is_a_strip_that_opens_and_folds(self) -> None:
        canvas = self.page.canvas
        self.assertIn("Night, 11:00 PM", canvas.night_btn.get_label())
        canvas.night_btn.emit("clicked")  # open it to plan in it
        self.assertTrue(self.page.night_open)
        self.assertGreater(len(self.page.layout.slots), 32)
        night = [f for _b, f in canvas.frees if f.kind == "night"]
        self.assertEqual(night[0].start, at("23:00"))
        self.assertIn("Fold the night", canvas.night_btn.get_label())
        canvas.night_btn.emit("clicked")
        self.assertFalse(self.page.night_open)
        self.assertEqual(len(self.page.layout.slots), 32)
        self.view.refresh_plan(self.plan, force=True)
        self.assertEqual(len(self.page.layout.slots), 32)  # folded stays folded

    def test_dragging_into_the_folded_night_opens_it_and_lands_there(self) -> None:
        from thirties.views import timeline
        canvas = self.page.canvas
        win = Gtk.Window(child=self.view, default_width=800, default_height=900)
        self.view.stack.set_visible_child_name("timeline")
        win.present()
        self.assertTrue(_iterate_until(lambda: canvas.get_width() > 0))
        movie = self.cards()["Movie"]
        x, y, w, h = canvas.lane_rect(canvas.get_width(), movie.card)
        drag = canvas.begin_gesture(x + w / 2, y + timeline.PITCH + 10)
        canvas._drag = drag
        into_night = canvas.y_of(len(self.page.layout.slots)) + 5 - drag["y"]
        canvas._drag_update(None, 0, into_night)
        self.assertTrue(self.page.night_open)  # reaching the strip opened it
        rows_down = into_night + timeline.PITCH  # on into the night: grabbed by its second thirty, it starts at 11
        call = canvas.gesture_call(drag, rows_down)
        self.assertEqual(call[0], "update_event")
        self.assertEqual(call[1]["start"], "11:00 PM")
        win.destroy()

    def test_planning_in_the_night_works_like_anywhere(self) -> None:
        self.page.canvas.night_btn.emit("clicked")
        button, night = next((b, f) for b, f in self.page.canvas.frees if f.kind == "night")
        pop = self.page._plan_here(button, night)
        self.assertEqual(pop.get_child().get_first_child().get_label(), "Plan something here")
        pop.entry.set_text("Watch the meteor shower")
        pop.add_btn.emit("clicked")
        name, args = self.calls[-1]
        self.assertEqual((name, args["title"], args["start"]), ("add_event", "Watch the meteor shower", "11:00 PM"))
        self.assertNotIn("happened", args)

    def test_a_past_block_takes_a_record_of_what_happened(self) -> None:
        button, past = next((b, f) for b, f in self.page.canvas.frees if f.kind == "past"
                            and f.start == at("16:00"))
        self.assertTrue(button.has_css_class("tl-past"))
        self.assertEqual(button.get_tooltip_text(), "Add what happened here")
        pop = self.page._plan_here(button, past)
        self.assertEqual(pop.get_child().get_first_child().get_label(), "What happened here?")
        pop.entry.set_text("Fixed the bike chain")
        pop.blocks.set_value(2)
        pop.add_btn.emit("clicked")
        self.assertEqual(self.calls[-1], ("add_event", {"title": "Fixed the bike chain", "start": "4:00 PM",
                                                         "duration": "60 minutes", "happened": True}))

    def test_the_tick_logs_the_outcome_like_the_day_page(self) -> None:
        set_debug_time(at("20:10"))
        self.view.refresh_plan(self.plan, force=True)
        cards = self.cards()
        cards["Movie"].tick.emit("clicked")
        self.assertEqual(self.calls[-1], ("log_outcome", {"event": "movie", "status": "done", "finished": "8:10 PM"}))
        cards["Lunch with Kim"].tick.emit("clicked")  # the user's own event, past: it happened at its time
        self.assertEqual(self.calls[-1], ("log_outcome", {"event": "cal:lunch", "status": "done"}))

    def test_a_done_item_is_struck_through_and_its_tick_filled(self) -> None:
        from thirties_core.models import SpanStatus
        movie = next(s for s in self.plan.spans if s.id == "movie")
        movie.status = SpanStatus.DONE
        view = DayView(self.plan)
        card = {w.card.span.title: w for w in view.timeline.canvas.cards}["Movie"]
        self.assertIn("<s>Movie</s>", card.title_label.get_label())
        self.assertTrue(card.tick.has_css_class("checked"))
        self.assertFalse(card.tick.get_sensitive())
        self.assertTrue(card.has_css_class("done"))

    def test_the_hand_moves_with_the_clock(self) -> None:
        before = self.page.layout.now_row
        set_debug_time(at("19:40"))
        self.view.tick()
        self.assertAlmostEqual(self.page.layout.now_row - before, 1.0)
        self.assertFalse(self.page.layout.now_daylight)  # after sunset: the moon

    def test_plan_something_in_a_free_stretch(self) -> None:
        from thirties_core.plan_tools import PlanTools
        from thirties_core.timeline_layout import stretch_options
        tools = PlanTools(self.plan, [], self.sched)
        self.page.stretch_options = lambda stretch, minutes: stretch_options(tools, self.plan, stretch, minutes,
                                                                             at("19:10"))
        self.page.suggestions = lambda: [{"task_id": "t1", "title": "Call the bank", "why": "due today"}]
        button, evening = [(b, f) for b, f in self.page.canvas.frees if f.kind == "free"][1]
        win = Gtk.Window(child=self.view, default_width=800, default_height=700)
        self.view.stack.set_visible_child_name("timeline")
        win.present()
        self.assertTrue(_iterate_until(button.get_mapped))
        pop = self.page._plan_here(button, evening)
        self.assertIsInstance(pop, PlanHerePopover)
        self.assertIn("Right after Movie", [c.get_label() for c, _ in pop.choices])
        pop._pick({"task_id": "t1", "title": "Call the bank"})
        pop.blocks.set_value(2)
        pop.choices[-1][0].set_active(True)
        pop.add_btn.emit("clicked")
        name, args = self.calls[-1]
        self.assertEqual(name, "add_event")
        self.assertEqual(args, {"title": "Call the bank", "start": format_clock(pop.choices[-1][1].start),
                                "duration": "60 minutes", "category": "task", "task_id": "t1"})
        win.destroy()

    def test_the_week_shows_seven_days_their_free_time_and_the_weeks_chips(self) -> None:
        from thirties_core.timeline_layout import week_days
        stored = {"units": "blocks"}
        self.page.get_units = lambda: stored["units"]
        self.page.set_units = lambda units: stored.update(units=units)
        self.page.threaded_week = False
        self.page.load_week = lambda anchor, days: ([self.sched.build_day_plan(d)[0] for d in days],
                                                    [{"item_id": "door", "title": "Fix the door", "list": "Home"}])
        self.page.stack.set_visible_child_name("week")
        week = self.page.week
        self.assertEqual([c.day for c in week.layout.columns], week_days(DAY))
        self.assertEqual(week.title.get_text(), "This week")
        self.assertTrue(week.total.get_text().endswith("blocks free"))
        self.assertEqual(week.frees[3].get_text(), "5 blocks free")  # today, from now on
        self.assertEqual(week.frees[0].get_text(), "")  # Monday is over
        self.assertTrue(week.heads[3].has_css_class("accent"))
        # Work is a container: what's during it is inset inside it, the rest takes the full width
        from thirties.views import timeline
        rects = {b.span.title: r for b, r in week.areas[3]._bar_rects(100, 320)}
        lunch_x, after_x = rects["Lunch with Kim"][0], rects["Movie"][0]
        self.assertEqual(lunch_x - after_x, timeline.WORK_INSET - 2)
        self.assertEqual(week.legend.entries, ["one-off", "daily", "project time", "calendar"])
        self.assertEqual(self.page.day_legend.entries[-4:],
                         ["one-off", "daily", "project time", "calendar"])  # in the Day tab's key too
        chip = week.chip_box.get_first_child()
        self.assertEqual(chip.chip["title"], "Fix the door")
        week.on_pin("door", DAY + timedelta(days=1))  # dropped onto Friday
        self.assertEqual(self.calls[-1], ("pin_to_period", {"task": "door", "when": "2026-10-16"}))
        self.assertTrue(self.page.units_toggle.is_ancestor(week.head))  # beside the week's free time
        self.page.units_toggle.set_active_name("hours")
        self.assertEqual(stored["units"], "hours")
        self.assertEqual(week.frees[3].get_text(), "2½ h free")
        # the hands move with the clock while the week is up, with no reload (10-31: they stood still)
        self.page.load_week = None
        before = week.areas[3].column.now
        set_debug_time(at("19:40"))
        self.view.tick()
        self.assertGreater(week.areas[3].column.now, before)
        self.assertFalse(week.areas[3].column.now_daylight)  # after sunset: the moon
        self.assertEqual(week.frees[3].get_text(), "2 h free")  # today's free time, from the new now
        self.page.stack.set_visible_child_name("day")
        self.assertEqual(self.page.periods.get_active_name(), "day")

    def test_an_idle_minute_moves_the_hand_without_laying_the_day_out_again(self) -> None:
        from thirties.views import timeline
        laid_out = []
        real = timeline.day_layout

        def counted(*args, **kwargs):
            laid_out.append(args[1])
            return real(*args, **kwargs)
        self.addCleanup(setattr, timeline, "day_layout", real)
        timeline.day_layout = counted
        self.view.tick()  # the first tick lays the day out for now
        laid_out.clear()
        row = self.page.layout.now_row
        for minute in range(11, 30):  # twenty idle minutes, ticked twice a minute as the window does
            for _ in range(2):
                set_debug_time(at(f"19:{minute:02d}"))
                self.view.tick()
        self.assertEqual(laid_out, [])  # nothing begun or ended, no thirty gone by: no new layout
        self.assertGreater(self.page.layout.now_row, row)  # the hand moved all the same
        self.assertAlmostEqual(self.page.layout.now_row, real(self.plan, at("19:29")).now_row)
        set_debug_time(at("19:30"))  # a thirty went by: laid out once, then idle again
        self.view.tick()
        self.view.tick()
        self.assertEqual(len(laid_out), 1)

    def test_work_is_one_hatched_card_under_the_items(self) -> None:
        work = [(lbl.get_text(), c.row, c.rows) for lbl, c in self.page.canvas.work]
        self.assertEqual(work, [("Work", 3, 15)])
        self.assertNotIn("Work", self.cards())  # no tick, not draggable: a card of its own kind

    def present_timeline(self):
        win = Gtk.Window(child=self.view, default_width=800, default_height=700)
        self.view.stack.set_visible_child_name("timeline")
        win.present()
        self.assertTrue(_iterate_until(lambda: self.page.canvas.get_width() > 0 and self.cards()["Movie"].get_mapped()))
        self.addCleanup(win.destroy)
        return win

    def test_drag_moves_and_edges_resize_through_update_event(self) -> None:
        from thirties.views import timeline
        self.present_timeline()
        canvas = self.page.canvas
        movie = self.cards()["Movie"]
        x, y, w, h = canvas.lane_rect(canvas.get_width(), movie.card)
        body = canvas.begin_gesture(x + w / 2, y + timeline.PITCH + 10)  # grabbed by its second thirty
        self.assertEqual((body["mode"], body["grab"]), ("move", 1))
        self.assertEqual(canvas.gesture_call(body, 2 * timeline.PITCH),  # by hand: alongside whatever is there
                         ("update_event", {"event": "movie", "start": "9:00 PM", "alongside": True}))
        self.assertEqual(canvas.gesture_call(body, -4 * timeline.PITCH, push=True)[1],
                         {"event": "movie", "start": "6:00 PM", "push_later": True})  # Shift: push what follows
        bottom = canvas.begin_gesture(x + w / 2, y + h - 2)
        self.assertEqual(bottom["mode"], "bottom")
        self.assertEqual(canvas.gesture_call(bottom, timeline.PITCH),
                         ("update_event", {"event": "movie", "end": "10:00 PM", "alongside": True}))
        top = canvas.begin_gesture(x + w / 2, y + 2)
        self.assertEqual(canvas.gesture_call(top, timeline.PITCH)[1],
                         {"event": "movie", "start": "8:30 PM", "end": "9:30 PM", "alongside": True})
        from gi.repository import Graphene
        _ok, point = movie.tick.compute_point(canvas, Graphene.Point().init(5, 5))
        self.assertIsNone(canvas.begin_gesture(point.x, point.y))  # pressing the tick doesn't drag
        lunch = self.cards()["Lunch with Kim"]
        lx, ly, lw, _lh = canvas.lane_rect(canvas.get_width(), lunch.card)
        self.assertIsNone(canvas.begin_gesture(lx + lw / 2, ly + 10))  # calendar events are fixed
        self.assertTrue(lunch.has_css_class("fixed"))

    def test_delete_removes_it_with_undo(self) -> None:
        toasts = []
        self.page.toast = lambda title, undo: toasts.append((title, undo))
        self.present_timeline()
        movie = self.cards()["Movie"]
        pop = self.page.canvas._open_card(movie)  # a tap: its real times, and Remove
        pop.remove_button.emit("clicked")
        self.assertEqual(self.calls[-1], ("remove_event", {"event": "movie"}))
        self.assertEqual(toasts[0][0], "Removed Movie")
        toasts[0][1]()  # Undo
        self.assertEqual(self.calls[-1], ("add_event", {"title": "Movie", "start": "8:00 PM", "end": "9:30 PM",
                                                         "alongside": True}))
        lunch = self.cards()["Lunch with Kim"]
        self.page.canvas.on_delete(lunch.card)
        self.assertEqual(self.calls[-1][0], "add_event")  # a calendar event can't be removed here

    def test_units_follow_the_setting(self) -> None:
        self.page.get_units = lambda: "hours"
        self.view.refresh_plan(self.plan)  # nothing changed in the plan: the units are still read
        self.assertEqual(self.page.units_toggle.get_active_name(), "hours")

    # --- the Month and Year tabs ---

    def period_page(self):
        from thirties_core.period_summary import load_month, load_year
        self.loaded = []
        self.opened = []
        self.page.threaded_week = False
        self.page.load_month = lambda m: self.loaded.append(m) or load_month(self.sched, m, DAY)
        self.page.load_year = lambda y: self.loaded.append(y) or load_year(self.sched, y, DAY)
        self.page.open_day = self.opened.append

    def test_one_centred_switch_for_day_week_month_and_year(self) -> None:
        self.period_page()
        self.assertEqual([t.get_name() for t in self.page.periods.get_toggles()], ["day", "week", "month", "year"])
        self.assertEqual(self.page.periods.get_parent().get_halign(), Gtk.Align.CENTER)
        self.page.periods.set_active_name("month")
        self.assertEqual(self.page.stack.get_visible_child_name(), "month")
        self.page.stack.set_visible_child_name("year")
        self.assertEqual(self.page.periods.get_active_name(), "year")

    def test_the_month_shows_each_days_names_with_done_ones_ticked_and_opens_a_day(self) -> None:
        from thirties_core.horizons import HorizonPlans, period_of
        from thirties_core.models import SpanStatus
        dinner = self.sched.state_db.get_span("dinner")
        dinner.status = SpanStatus.DONE
        self.sched.state_db.upsert_span(dinner)
        plans = HorizonPlans(self.sched.state_db)
        plans.put("t_shed", "Shed clear-out", "n1", "Home", period_of("month", DAY))
        plans.set_effort(f"{period_of('month', DAY).key}|t_shed", 3, 60)
        plans.put("t_door", "Fix the door", "n1", "Home", period_of("week", DAY), (DAY + timedelta(days=1)).isoformat())
        self.period_page()
        self.page.stack.set_visible_child_name("month")
        month = self.page.month
        self.assertEqual(self.loaded, [DAY.replace(day=1)])
        self.assertEqual(month.title.get_text(), "October 2026")
        cell = month.cells[DAY]
        names = [lbl.get_label() for lbl in cell.names]
        self.assertEqual(len(names), 4)  # four names, then "+1 more"
        self.assertIn("Lunch with Kim", names[0])
        self.assertIn("✓ <s>Dinner</s>", " ".join(month.rows[DAY].get_subtitle().split("\n")))
        self.assertIn("Fix the door", month.cells[DAY + timedelta(days=1)].names[0].get_label())  # pinned to Friday
        self.assertTrue(cell.has_css_class("today"))
        self.assertEqual([(h, e.title, e.note()) for h, e in month.efforts.lines],
                         [("This month", "Shed clear-out", "0 of 3 sessions done")])
        cell.emit("clicked")  # a day opens on the Day tab
        self.assertEqual(self.opened, [DAY])
        self.assertEqual(self.page.stack.get_visible_child_name(), "day")
        self.page.stack.set_visible_child_name("month")
        month.next.emit("clicked")
        self.assertEqual(self.loaded[-1], date(2026, 11, 1))
        self.assertEqual(month.title.get_text(), "November 2026")

    def test_a_narrow_month_is_a_list_of_its_days(self) -> None:
        from thirties.views.timeline import MonthPage
        from thirties_core.period_summary import load_month
        month = MonthPage()  # sized by hand: the headless session's window manager decides a window's size
        month.show_month(load_month(self.sched, DAY, DAY))
        for width, shown in ((360, "list"), (1000, "grid"), (360, "list")):
            month.measure(Gtk.Orientation.HORIZONTAL, -1)
            month.measure(Gtk.Orientation.VERTICAL, width)
            month.allocate(width, 700, -1, None)
            self.assertTrue(_iterate_until(lambda: month.views.get_visible_child_name() == shown), width)
        self.assertEqual(list(month.rows), [DAY])  # only the days with something (and today)
        self.assertIn("Dinner", month.rows[DAY].get_subtitle())

    def test_the_year_shows_twelve_months_with_efforts_and_opens_a_month(self) -> None:
        from thirties_core.horizons import HorizonPlans, period_of
        plans = HorizonPlans(self.sched.state_db)
        plans.put("t_shed", "Shed clear-out", "n1", "Home", period_of("year", DAY), "2026-10-01")
        plans.set_effort(f"{period_of('year', DAY).key}|t_shed", 6, 60)
        plans.put("t_bulbs", "Plant the bulbs", "n1", "Home", period_of("month", date(2026, 11, 1)))
        self.period_page()
        self.page.stack.set_visible_child_name("year")
        year = self.page.year
        self.assertEqual(self.loaded, [2026])
        self.assertEqual(year.title.get_text(), "2026")
        self.assertEqual(len(year.cards), 12)
        self.assertEqual(year.cards[10].lines, ["Plant the bulbs"])
        self.assertEqual([(h, e.title) for h, e in year.efforts.lines], [("October–December", "Shed clear-out")])
        self.assertTrue(year.cards[9].has_css_class("current"))
        year.cards[10].emit("clicked")
        self.assertEqual(self.page.stack.get_visible_child_name(), "month")
        self.assertEqual(self.loaded[-1], date(2026, 11, 1))
        self.page.stack.set_visible_child_name("year")
        year.next.emit("clicked")
        self.assertEqual(self.loaded[-1], 2027)

    def test_a_week_bar_with_room_shows_its_name(self) -> None:
        import cairo
        self.page.threaded_week = False
        self.page.load_week = lambda anchor, days: ([self.sched.build_day_plan(d)[0] for d in days], [])
        self.page.stack.set_visible_child_name("week")
        area = self.page.week.areas[3]
        drawn = []
        from thirties.views import timeline
        real = timeline.WeekColumnArea._draw_name
        with unittest.mock.patch.object(timeline.WeekColumnArea, "_draw_name",
                                        lambda *a: drawn.append(a[3].span.title) or real(*a[1:])):
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 120, 320)
            area._draw(area, cairo.Context(surface), 120, 320)
        self.assertIn("Movie", drawn)  # every bar is offered; the long enough ones get their name

@unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
class ChatPanelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sched = make_scheduler()
        set_debug_time(at("19:10"))

    def tearDown(self) -> None:
        set_debug_time(None)

    def manager(self):
        plan, pending = self.sched.build_day_plan(DAY)
        return ConversationManager(plan, [], pending, self.sched, inference_engine=MockInferenceEngine(), active_notes=[])

    def bubbles(self, panel):
        return [c.text for c in list(_children(panel.messages_box)) if hasattr(c, "text")]

    def test_an_empty_chat_shows_no_assistant_bubble(self) -> None:
        panel = ChatPanel(self.manager())
        self.assertEqual(self.bubbles(panel), [])  # nothing before the morning's message: the input's hint is enough
        panel.send_user_text("Plan my evening")
        self.assertTrue(_iterate_until(lambda: not panel.is_busy))
        self.assertEqual([r for r, _ in panel.chat_history], ["user", "assistant"])
        self.assertEqual([m["role"] for m in panel.conversation_manager.history()], ["user", "assistant"])
        panel.set_conversation_manager(self.manager())  # reopened: what was said, nothing added
        self.assertEqual(self.bubbles(panel)[0], "Plan my evening")

    def test_whats_next_shows_one_line_per_item_in_the_chat_and_after_a_restart(self) -> None:
        from tests.test_conversation import reply
        self.sched.config.assistant.after_change = "rest"
        from tests.fixtures import morning_sent
        morning_sent(self.sched.state_db)  # a reply later in the day, not the morning's
        for sid, title, start, end in (("dinner", "Dinner", "20:00", "21:00"), ("glaze", "Glazing", "21:00", "22:00"),
                                       ("bins", "Bins out", "22:00", "22:30")):
            self.sched.state_db.upsert_span(EventSpan(sid, title, at(start), at(end), SpanCategory.ACTIVITY))
        engine = MockInferenceEngine()
        plan, pending = self.sched.build_day_plan(DAY)
        manager = ConversationManager(plan, [], pending, self.sched, inference_engine=engine, active_notes=[])
        engine.set_next_response(reply('CALL place {"title": "Quilting", "start": "19:30", "minutes": 30, "overlap": "share"}'))
        engine.set_next_response(reply("Quilting's on at 7:30."))
        out = manager.send_user_message("quilting at 7:30")
        rows = out.split("\n\n")[-1].splitlines()
        self.assertIn("7:30 PM – Quilting", rows)

        def shown(panel):  # the agent bubbles' text as the label shows it (plain text: no markup to fold lines)
            labels = [w for w in _walk(panel.messages_box) if isinstance(w, Gtk.Label)
                      and w.has_css_class("chat-bubble-agent")]
            self.assertFalse(labels[-1].get_use_markup())
            return labels[-1].get_label().splitlines()
        panel = ChatPanel(manager)
        for row in rows:
            self.assertIn(row, shown(panel))  # one line per item, in the chat
        persist_conversation(manager)
        plan, pending = self.sched.build_day_plan(DAY)
        again = ChatPanel(ConversationManager(plan, [], pending, self.sched, inference_engine=MockInferenceEngine(),
                                              active_notes=[]))  # the app opened again: the stored conversation
        for row in rows:
            self.assertIn(row, shown(again))

    def test_messages_show_when_they_arrived(self) -> None:
        manager = self.manager()
        manager.send_user_message("first")
        panel = ChatPanel(manager)
        times = [c.time_text for c in _children(panel.messages_box) if hasattr(c, "time_text")]
        self.assertEqual(times, ["7:10 PM", "7:10 PM"])  # soak friction 2

    def test_a_message_the_phone_never_got_says_so_quietly(self) -> None:
        manager = self.manager()
        manager.add_assistant_message("📝 Added Oil the bike chain to Chores.", undelivered=True)
        manager.record_exchange("/day", "Today: Taxes at 5.")
        panel = ChatPanel(manager)
        times = [c.time_text for c in _children(panel.messages_box) if hasattr(c, "time_text")]
        self.assertEqual(times, ["7:10 PM · not delivered to your phone", "7:10 PM", "7:10 PM"])
        self.assertEqual(self.bubbles(panel), ["📝 Added Oil the bike chain to Chores.", "/day", "Today: Taxes at 5."])

    def test_more_can_be_sent_while_a_reply_is_on_its_way(self) -> None:
        panel = ChatPanel(self.manager())
        panel.send_user_text("one")
        self.assertTrue(panel.text_view.get_sensitive())
        panel.send_user_text("two")
        self.assertEqual(self.bubbles(panel)[-2:], ["one", "two"])  # shown at once, before the reply
        self.assertTrue(_iterate_until(lambda: not panel.is_busy, timeout=10))
        self.assertEqual([m["role"] for m in panel.conversation_manager.history()],
                         ["user", "user", "assistant"])  # one reply for both

    def test_new_conversation_and_switching_survive_refresh(self) -> None:
        manager = self.manager()
        manager.send_user_message("first")
        persist_conversation(manager)
        panel = ChatPanel(manager)
        panel.new_conversation()
        self.assertEqual(manager.history(), [])
        manager.send_user_message("second")
        persist_conversation(manager)

        convs = manager.conversations_for_day()
        self.assertEqual(len(convs), 2)
        panel.switch_conversation(convs[0].id)
        manager.refresh()  # would move to the latest conversation
        panel.after_store_refresh()
        self.assertEqual(manager.conversation.id, convs[0].id)
        self.assertEqual(self.bubbles(panel)[0], "first")


@unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
class ProfileDialogTests(unittest.TestCase):
    def test_edit_profile_and_memory(self) -> None:
        manager = ConversationManager(*self._day(), inference_engine=MockInferenceEngine(), active_notes=[])
        services = manager.tools.services
        services.memory.add("Probation items are maybes")
        services.memory.add("Wrong note")
        changes = []
        dialog = ProfileMemoryDialog(services.profile, services.memory, on_changed=lambda: changes.append(1))

        buf = dialog.profile_buffer
        buf.set_text(buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
                     .replace("## Preferences\n(empty)", "## Preferences\n- Deep work before lunch"))
        dialog._on_save_profile()
        self.assertEqual(services.profile.sections()["Preferences"], "- Deep work before lunch")

        dialog._note_rows[0].set_text("Probation items are maybes; never push them")
        dialog._on_note_apply(dialog._note_rows[0])
        dialog._on_note_delete(None, dialog._note_rows[1])
        self.assertEqual([n.text for n in services.memory.notes()], ["Probation items are maybes; never push them"])
        self.assertEqual(len(changes), 3)

    def test_outdated_memory_notes_are_marked_and_can_be_kept(self) -> None:
        from thirties_core.memory_audit import to_review
        manager = ConversationManager(*self._day(), inference_engine=MockInferenceEngine(), active_notes=[])
        services = manager.tools.services
        services.memory.add("Probation items are maybes")
        services.memory.add("Items don't cross block boundaries")
        dialog = ProfileMemoryDialog(services.profile, services.memory)
        flagged = [r for r in dialog._note_rows if r.has_css_class("warning")]
        self.assertEqual([r.get_text() for r in flagged], ["Items don't cross block boundaries"])
        self.assertTrue(flagged[0].get_title().startswith("Thirties already does this by itself. Remove this note?"))
        def walk(widget):
            for child in _children(widget):
                yield child
                yield from walk(child)
        keep = next(c for c in walk(flagged[0]) if isinstance(c, Gtk.Button) and c.get_label() == "Keep")
        keep.emit("clicked")
        self.assertEqual(to_review(manager.scheduler.state_db), [])
        self.assertFalse(any(r.has_css_class("warning") for r in dialog._note_rows))
        self.assertEqual(len(services.memory.notes()), 2)  # kept, not deleted

    def test_lists_roles_and_urgency(self) -> None:
        from thirties_core.lists import ListCatalog
        from thirties_core.models import TaskItem
        sched = make_scheduler()
        catalog = ListCatalog(sched.state_db)
        catalog.set_role("n1", "list", "Errands", source="guess")
        catalog.set_urgency("t1", "soon", source="guess")
        notes = [{"id": "n1", "title": "Errands", "source_notebook": "Tasks", "body": ""},
                 {"id": "n2", "title": "Studio opening", "source_notebook": "Tasks", "body": ""}]
        tasks = [TaskItem(id=t, source_notebook="Tasks", title=title, is_checkbox_item=True, parent_note_id="n1",
                          parent_note_title="Errands") for t, title in (("t1", "Call the bank"), ("t2", "Buy stamps"))]
        changes = []
        dialog = ProfileMemoryDialog(None, None, on_changed=lambda: changes.append(1), lists=catalog,
                                     load_lists=lambda: (notes, tasks))
        page = dialog.lists_page
        page.reload()
        groups = _rows_of_type(page.page, Adw.PreferencesGroup)
        self.assertEqual([g.get_title() for g in groups], ["Tasks"])  # no blurb above the notebooks
        self.assertEqual([g.get_description() or "" for g in groups], [""])
        errands = page.note_rows["n1"]
        self.assertEqual(errands.get_subtitle(), "List · guessed · 2 items")
        self.assertEqual(page.note_rows["n2"].get_subtitle(), "Not sorted yet")
        errands.set_expanded(True)
        self.assertTrue(page.item_buttons["t1"]["soon"].get_active())  # the guess is the starting value
        page.item_buttons["t1"]["whenever"].set_active(True)
        row = catalog.urgencies()["t1"]
        self.assertEqual((row["urgency"], row["source"]), ("whenever", "user"))
        self.assertEqual(changes, [1])

    def test_routines_with_steps_and_without(self) -> None:
        from tests.test_routines import FIRST, SECOND, RoutineCase
        from thirties_core.routines import RoutineBook
        case = RoutineCase()
        case.setUp()
        self.addCleanup(case.doCleanups)
        routines = case.t.assistant.routines
        routines.set_routine(routine="Studio opening", parts=[{"start": "9:00 AM", "items": FIRST},
                                                               {"start": "3:00 PM", "items": SECOND}])
        changes = []
        dialog = ProfileMemoryDialog(None, None, on_changed=lambda: changes.append(1), routines=lambda: routines)
        page = dialog.routines_page
        page.reload()
        groups = _rows_of_type(page.page, Adw.PreferencesGroup)
        self.assertEqual([(g.get_title(), g.get_description() or "") for g in groups],
                         [("Routines", "")])
        morning = page.routine_rows["Studio opening"]
        self.assertEqual(morning.get_subtitle(), "Every day · 9:00 AM and 3:00 PM")
        self.assertEqual(morning.part_rows[1]["steps"].get_text(), ", ".join(SECOND))
        # every 12 days, through set_routine
        page.routine_rows["Deep Clean"].repeat_row.set_selected(1)
        page.routine_rows["Deep Clean"].every_row.set_value(12)
        _iterate_until(lambda: "every 12 days" in page.routine_rows["Deep Clean"].get_subtitle().lower())
        self.assertEqual(RoutineBook(case.sched.state_db).get("n_clean").repeat, {"every": "days", "n": 12})
        # a part's usual time and fallback
        morning = page.routine_rows["Studio opening"]
        morning.part_rows[1]["time"].set_text("5:00 PM")
        morning.part_rows[1]["fallback"].set_text("after work")
        morning.part_rows[1]["time"].emit("apply")
        parts = RoutineBook(case.sched.state_db).get("n_routine").parts
        self.assertEqual([(p["at"], p["fallback"]) for p in parts], [("09:00", ""), ("17:00", "after work")])
        page.routine_rows["Studio opening"].fixed_row.set_active(True)
        _iterate_until(lambda: "fixed" in page.routine_rows["Studio opening"].get_subtitle())
        # ones without steps, among the others: the defaults offered again, one added, then removed
        _iterate_until(lambda: "Deep Clean" in page.routine_rows)
        page.offer_button.emit("clicked")
        self.assertEqual([r.get_title() for r in page.offer_rows], ["Lunch", "Dinner"])
        next(c for c in _walk(page.offer_rows[1]) if isinstance(c, Gtk.Button) and c.get_label() == "Add").emit("clicked")
        _iterate_until(lambda: "Dinner" in page.routine_rows)
        self.assertEqual(page.routine_rows["Dinner"].get_subtitle(), "Every day · 6:00 PM · 1 hour")
        page.new_routine.name_row.set_text("Stretch")
        page.new_routine.repeat_row.set_selected(1)  # every few days: two, unless changed
        self.assertTrue(page.new_routine.every_row.get_visible())
        page.new_routine.fields["time"].set_text("after Dinner")
        page.new_routine.add_row_button.emit("activated")
        _iterate_until(lambda: "Stretch" in page.routine_rows)
        self.assertEqual(page.routine_rows["Stretch"].get_subtitle(), "Every other day · after Dinner · 30 min")
        page.routine_rows["Stretch"].every_row.set_value(3)
        _iterate_until(lambda: "every 3 days" in page.routine_rows["Stretch"].get_subtitle().lower())
        page.routine_rows["Stretch"].fields["fixed"].set_active(True)
        _iterate_until(lambda: "fixed" in page.routine_rows["Stretch"].get_subtitle())
        page.routine_rows["Dinner"].remove_row.emit("activated")
        _iterate_until(lambda: "Dinner" not in page.routine_rows)
        stored = RoutineBook(case.sched.state_db).own()
        self.assertEqual([(r.title, r.repeat, r.at, r.fixed) for r in stored],
                         [("Stretch", {"every": "days", "n": 3}, "19:00", True)])
        self.assertTrue(changes)

    def _day(self):
        sched = make_scheduler()
        plan, pending = sched.build_day_plan(DAY)
        return plan, [], pending, sched


def _walk(widget):
    for child in _children(widget):
        yield child
        yield from _walk(child)


def _children(widget):
    child = widget.get_first_child()
    while child is not None:
        yield child
        child = child.get_next_sibling()


def _combo_rows(widget):
    """Every ComboRow under ``widget``, by title."""
    found = {}
    for child in _children(widget):
        if isinstance(child, Adw.ComboRow):
            found[child.get_title()] = child
        found.update(_combo_rows(child))
    return found



@unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
class SetupAndPreferencesTests(unittest.TestCase):
    def setUp(self) -> None:
        from unittest import mock
        from thirties_core.app_core import AppCore
        from thirties_core.config import ThirtiesConfig
        from tests.fixtures import temp_dir
        env = mock.patch.dict(os.environ, {"XDG_DATA_HOME": temp_dir("thirties_gui_data_"),
                                           "THIRTIES_JOPLIN_PEER_HOME": temp_dir("thirties_gui_peer_")})
        env.start()
        self.addCleanup(env.stop)
        self.core = AppCore(use_keyring=False, config=ThirtiesConfig())
        self.app = mock.MagicMock()

    def test_setup_saves_choices_applies_them_and_finishes(self):
        done = []
        win = SetupWindow(application=None, core=self.core, on_done=lambda: done.append(True))
        win.app = self.app
        win._finish(None)  # no location yet: refused
        self.assertEqual(done, [])
        win.ctx.set("general.latitude", 51.5)
        win.ctx.set("general.longitude", -0.12)
        win.ctx.set("general.work_days", ["sat", "sun"])
        win._finish(None)
        self.assertEqual(done, [True])
        self.assertTrue(self.core.setup_done)
        self.assertEqual(self.core.settings.get("assistant.brain"), "frontier")  # Gemini while Gemma isn't ready
        self.assertEqual(self.core.config.general.work_days, ["sat", "sun"])  # applied live
        self.app.request_background_permission.assert_called_once()

    def test_the_main_menu_keeps_its_assistant_section(self):
        import re
        from pathlib import Path
        from gi.repository import GLib, Gtk
        ui = Path(__file__).resolve().parent.parent / "src" / "window.ui"
        menu_xml = re.search(r'<menu id="primary_menu">.*?</menu>', ui.read_text(), re.S).group(0)
        menu = Gtk.Builder.new_from_string(f"<interface>{menu_xml}</interface>", -1).get_object("primary_menu")
        label = menu.get_item_attribute_value(0, "label", GLib.VariantType.new("s")).get_string()
        self.assertEqual(label, "Assistant")
        section = menu.get_item_link(0, "section")
        targets = [section.get_item_attribute_value(i, "target", GLib.VariantType.new("s")).get_string()
                   for i in range(section.get_n_items())]
        from thirties_core.assistant_choice import CHOICES
        self.assertEqual(targets, [key for key, _label in CHOICES])  # the same choices as Preferences

    def test_the_assistant_note_says_debug_mode_plainly(self):
        group = settings_rows.brain_group(settings_rows.SettingsContext(self.core))
        self.assertEqual(group.get_description(), settings_rows.NOT_READY)
        self.assertIn("Gemma", group.get_description())
        self.assertTrue(group.get_visible())

    def test_setup_sorts_the_lists_and_shows_its_guesses(self):
        from unittest import mock
        private = "Bring the blood test results to the next appointment"
        notes = [{"id": "n1", "title": "Errands", "source_notebook": "1. Tasks", "body": "- [ ] Call the bank"},
                 {"id": "n2", "title": "Cheat sheet", "source_notebook": "5. Misc", "body": "# Python"},
                 {"id": "n3", "title": "Health", "source_notebook": "1. Tasks", "body": f"- {private}"}]
        self.core.joplin_engine = mock.MagicMock()
        self.core.joplin_engine.fetch_active_notes.return_value = notes
        self.core.joplin_engine.fetch_tasks.return_value = []
        sorter = mock.MagicMock()
        from thirties_core.privacy import SHIELD
        sent = []
        sorter.role.side_effect = lambda note: sent.append(SHIELD.redact(note["body"])) or \
            {"n1": "list", "n2": "ignore", "n3": "ignore"}[note["id"]]
        with mock.patch("thirties_core.brains.list_sorter.list_sorter_for", return_value=sorter):
            win = SetupWindow(application=None, core=self.core, on_done=lambda: None)
            page = next(p for p in win._pages if p.get_title() == "Your Lists")
            page.emit("shown")
            self.assertTrue(_iterate_until(lambda: page.status.get_title().startswith("Here's what")))
        self.assertEqual(page.lists.note_rows["n1"].get_subtitle(), "List · guessed")
        self.assertTrue(page.lists.notebook_switches["1. Tasks"].get_active())
        self.assertFalse(page.lists.notebook_switches["5. Misc"].get_active())  # nothing to do in it, it seems
        sorter.urgencies.assert_not_called()  # left for the background
        self.assertNotIn(private, " ".join(sent))  # a private note is hidden even on the very first run

    def test_message_levels_read_from_most_to_least(self):
        order = ("heavy", "medium", "light", "off")
        for i, level in enumerate(order):
            self.core.settings.set("assistant.message_level", level)
            group = settings_rows.messages_group(settings_rows.SettingsContext(self.core))
            row = _combo_rows(group)["How often Thirties messages you"]
            names = [row.get_model().get_string(n) for n in range(row.get_model().get_n_items())]
            self.assertEqual([x.split(":")[0] for x in names], ["High", "Medium", "Light", "Off"])
            self.assertEqual(row.get_selected(), i)
        for i, level in enumerate(order):
            row.set_selected(i)
            self.assertEqual(self.core.settings.get("assistant.message_level"), level)
        self.core.settings.set("assistant.message_level", "not a level")
        group = settings_rows.messages_group(settings_rows.SettingsContext(self.core))
        self.assertEqual(_combo_rows(group)["How often Thirties messages you"].get_selected(), 1)  # Medium

    def test_what_a_reply_shows_after_a_change(self):
        from thirties_core.settings import SETTINGS
        group = settings_rows.messages_group(settings_rows.SettingsContext(self.core))
        row = _combo_rows(group)["After a change, show"]
        self.assertEqual(row.get_selected(), 1)  # "The rest of today", by default
        for i, mode in enumerate(("nothing", "rest", "few")):
            row.set_selected(i)
            self.assertEqual(self.core.settings.get("assistant.after_change"), mode)
        self.assertEqual(SETTINGS["assistant.after_change"].scope, "shared")  # the same on every device

    def test_the_switches_chat_can_turn_off_are_here_too(self):
        from thirties_core.settings import SETTINGS
        group = settings_rows.messages_group(settings_rows.SettingsContext(self.core))
        switches = {r.get_title(): r for r in _rows_of_type(group, Adw.SwitchRow)}
        unmarked_title = "Unmarked items under check-ins"
        for title, key in ((unmarked_title, "assistant.after_change_unmarked"),
                           ("Say which block I'm in", "assistant.status_line")):
            row = switches[title]
            self.assertTrue(row.get_active())  # on by default
            row.set_active(False)
            self.assertIs(self.core.settings.get(key), False)
            self.assertEqual(SETTINGS[key].scope, "shared")  # one choice, read by chat and by each device

    def test_the_goodreads_export_folder_and_how_old_the_list_is(self):
        from datetime import datetime, timezone
        from tests.fixtures import temp_dir
        folder = Path(temp_dir("thirties_gr_exports_"))
        export = folder / "goodreads_library_export.csv"
        export.write_text((Path(__file__).parent / "fixtures_media" / "goodreads_library_export.csv")
                          .read_text(encoding="utf-8"), encoding="utf-8")
        when = datetime(2026, 11, 13, 15, tzinfo=timezone.utc).timestamp()
        os.utime(export, (when, when))
        ctx = settings_rows.SettingsContext(self.core)
        row = settings_rows.export_folder_row(ctx)
        self.assertIn("None chosen", row.get_subtitle())
        self.assertIn("My Books → Import/Export", row.get_subtitle())  # how to get one, until a list exists
        ctx.set("media.goodreads_export_dir", str(folder))  # what choosing the folder does
        row.update_status()
        self.assertEqual(row.status, "Reading list from your Goodreads export of November 13, 2026.")
        self.assertIn(str(folder), row.get_subtitle())
        from thirties_core.settings import SETTINGS
        self.assertEqual(SETTINGS["media.goodreads_export_dir"].scope, "device")  # this computer's own folder

    def test_preferences_has_every_page(self):
        dialog = PreferencesDialog(self.core, app=None)
        self.assertIsNotNone(dialog)
        group = settings_rows.schedule_group(settings_rows.SettingsContext(self.core))
        self.assertIsNotNone(group)

    def test_the_joplin_sync_peer_switch_status_and_details(self):
        from unittest import mock
        from thirties_core import joplin_peer as jp
        desk = jp.DesktopTarget(target=6, values={"path": "https://dav.example.com"}, found=True)
        with mock.patch.object(jp.JoplinPeer, "install_state", return_value="ready"), \
                mock.patch.object(jp.JoplinPeer, "installed_version", return_value="3.7.1"), \
                mock.patch.object(jp.JoplinPeer, "desktop_target", return_value=desk), \
                mock.patch.object(jp.JoplinPeer, "desktop_up", return_value=False), \
                mock.patch.object(jp.JoplinPeer, "node", return_value=(None, "")):
            ctx = settings_rows.SettingsContext(self.core)
            group = settings_rows.joplin_peer_group(ctx)
            self.assertEqual(group.target.get_subtitle(), "WebDAV, as in your Joplin app")
            self.assertTrue(_iterate_until(lambda: group.status.get_subtitle().startswith("Joplin 3.7.1")))
            self.assertEqual(group.status.get_subtitle(), "Joplin 3.7.1; not synced yet; needs the username, the password")
            group.switch.set_active(True)
            self.assertTrue(self.core.settings.get("joplin.peer_enabled"))
            self.assertEqual(len(self.core.settings.get("joplin.peer_token")), 48)  # its Data API token, made once
            token = self.core.settings.get("joplin.peer_token")
            group.switch.set_active(False)
            group.switch.set_active(True)
            self.assertEqual(self.core.settings.get("joplin.peer_token"), token)

    def test_starting_at_login_can_be_switched_off(self):
        # 10-31: an old copy started at login and there was no switch for it
        from unittest import mock
        app = mock.MagicMock()
        ctx = settings_rows.SettingsContext(self.core, app=app)
        group = settings_rows.messages_group(ctx)
        switches = {r.get_title(): r for r in _rows_of_type(group, Adw.SwitchRow)}
        login, background = switches["Start at login"], switches["Keep running in the background"]
        self.assertTrue(login.get_active() and login.get_sensitive())
        login.set_active(False)
        self.assertFalse(self.core.settings.get("background.autostart"))
        app.request_background_permission.assert_called_once()  # the portal takes it out of the login items
        background.set_active(False)
        self.assertFalse(login.get_sensitive())  # no background, no start at login
        self.assertEqual(app.request_background_permission.call_count, 2)

    def test_the_morning_message_settings(self):
        # 11-05: one "let me know when you're up" message, at sunrise or the wake-up time, with or without the items
        ctx = settings_rows.SettingsContext(self.core)
        group = settings_rows.messages_group(ctx)
        combos = {r.get_title(): r for r in _rows_of_type(group, Adw.ComboRow)}
        switches = {r.get_title(): r for r in _rows_of_type(group, Adw.SwitchRow)}
        first, items = combos["Morning message"], switches["List the day's items in it"]
        self.assertEqual(first.get_selected(), 0)  # default: at the wake-up time
        self.assertTrue(items.get_active())  # default: with the items
        first.set_selected(1)
        items.set_active(False)
        self.assertEqual(self.core.settings.get("assistant.morning_message_at"), "sunrise")
        self.assertFalse(self.core.settings.get("assistant.morning_message_items"))

    def test_each_weekday_can_differ_and_the_week_can_start_on_sunday(self):
        ctx = settings_rows.SettingsContext(self.core)
        group = settings_rows.week_group(ctx)
        expander, rows = group.days["sat"]
        self.assertEqual(expander.get_subtitle(), "Usual hours")
        self.assertFalse(rows["work_start_thirty"].get_sensitive())  # Saturday isn't a work day
        rows["sleep_end_thirty"].set_selected(18)  # up at 9 on Saturdays
        self.assertEqual(self.core.settings.get("general.week"), {"sat": {"sleep_end_thirty": 18}})
        self.assertEqual(expander.get_subtitle(), "No work · bed 11:00 PM · up 9:00 AM")
        expander, rows = group.days["fri"]
        rows["work_end_thirty"].set_selected(26)  # Fridays end at 1 PM: the last work thirty is 12:30
        self.assertEqual(self.core.settings.get("general.week")["fri"], {"work_end_thirty": 25})
        rows["work_end_thirty"].set_selected(32)  # back to the usual 4 PM: nothing differs
        self.assertNotIn("fri", self.core.settings.get("general.week"))
        first = _combo_rows(group)["Week starts on"]
        first.set_selected(6)
        self.assertEqual(self.core.settings.get("general.week_start"), "sun")
        ctx.flush()
        self.assertEqual(self.core.config.general.week, {"sat": {"sleep_end_thirty": 18}})  # applied live

    def test_free_time_units_in_preferences(self):
        group = settings_rows.timeline_group(settings_rows.SettingsContext(self.core))
        self.assertEqual(group.units_row.get_selected(), 0)  # blocks by default
        group.units_row.set_selected(1)
        self.assertEqual(self.core.settings.get("timeline.free_units"), "hours")

    def test_schedule_format_preferences_load_reorder_toggle_and_persist(self):
        ctx = settings_rows.SettingsContext(self.core)
        group = settings_rows.schedule_format_group(ctx)

        # Defaults loaded cleanly
        self.assertTrue(group.section_rows["now"]["switch"].get_active())
        self.assertTrue(group.section_rows["next"]["switch"].get_active())
        self.assertTrue(group.section_rows["not_marked"]["switch"].get_active())
        self.assertTrue(group.section_rows["if_time"]["switch"].get_active())
        self.assertFalse(group.section_rows["done"]["switch"].get_active())
        self.assertFalse(group.section_rows["now"]["up"].get_sensitive())
        self.assertFalse(group.section_rows["done"]["down"].get_sensitive())
        for key in ("clock_12h", "half_hour_blocks", "hide_envelopes_in_now",
                    "ranges_only_before_gap", "group_routines"):
            self.assertTrue(group.option_rows[key].get_active(), key)

        # Reorder: move "Not Marked Yet" up above "Next"
        group.section_rows["not_marked"]["up"].emit("clicked")
        saved = self.core.settings.get("schedule.format")
        self.assertEqual(saved["sections"], ["now", "not_marked", "next", "if_time"])

        # Toggle "Done today" on and "If there's time" off
        group.section_rows["done"]["switch"].set_active(True)
        group.section_rows["if_time"]["switch"].set_active(False)
        saved = self.core.settings.get("schedule.format")
        self.assertEqual(saved["sections"], ["now", "not_marked", "next", "done"])

        # Toggle display options and verify persistence on reload
        group.option_rows["clock_12h"].set_active(False)
        group.option_rows["group_routines"].set_active(False)
        saved = self.core.settings.get("schedule.format")
        self.assertEqual(saved, {
            "sections": ["now", "not_marked", "next", "done"],
            "clock_12h": False,
            "half_hour_blocks": True,
            "hide_envelopes_in_now": True,
            "ranges_only_before_gap": True,
            "group_routines": False,
        })

        # Reopening Preferences loads the saved order and toggles
        reloaded = settings_rows.schedule_format_group(settings_rows.SettingsContext(self.core))
        titles = [r.get_title() for r in _rows(reloaded.sections_box)]
        self.assertEqual(titles, ["Now", "Not Marked Yet", "Next", "Done today", "If there's time"])
        self.assertFalse(reloaded.option_rows["clock_12h"].get_active())
        self.assertFalse(reloaded.option_rows["group_routines"].get_active())
        self.assertTrue(reloaded.option_rows["half_hour_blocks"].get_active())

    def test_each_calendar_is_mine_show_only_or_ignored(self):
        from unittest import mock
        self.core.scheduler.calendar_engine = mock.MagicMock()
        self.core.scheduler.calendar_engine.list_calendars.return_value = [
            {"name": "taylor@example.com", "uid": "u1", "mine": True, "mode": ""},
            {"name": "Jamie", "uid": "u2", "mine": False, "mode": ""}]
        ctx = settings_rows.SettingsContext(self.core)
        group = settings_rows.calendars_group(ctx)
        rows = {}
        self.assertTrue(_iterate_until(lambda: rows.update(_combo_rows(group)) or len(rows) == 2))
        self.assertEqual(rows["taylor@example.com"].get_subtitle(), "Your commitments: planned around")
        self.assertEqual(rows["Jamie"].get_subtitle(),  # someone else's: left out unless invited
                         "Shown as someone else's; Thirties asks only when you're invited")
        rows["Jamie"].set_selected(2)  # Mine, Leave out unless invited, Ask, Show only, Ignore
        self.assertEqual(self.core.settings.get("calendar.modes"), {"jamie": "ask"})
        rows["Jamie"].set_selected(3)
        self.assertEqual(self.core.settings.get("calendar.modes"), {"jamie": "show"})


if __name__ == "__main__":
    unittest.main()
