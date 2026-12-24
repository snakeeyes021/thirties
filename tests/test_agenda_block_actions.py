"""An Agenda card with two or more items to mark has one ✓ and one ✗ for all of them.

Run with ``python3 tests/headless.py -m unittest tests.test_agenda_block_actions``; skipped anywhere else. Test data
is invented.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from tests.fixtures import DAY, at, event, make_scheduler
from tests.test_gui import GTK, _iterate_until, _rows_of_type
from thirties_core.astronomy import set_debug_time
from thirties_core.models import EventSpan, SpanCategory, SpanStatus

if GTK:
    from tests.test_gui import Adw, GLib, Gtk  # noqa: F401  (the package symlink is set up there)
    from thirties.views.agenda import AgendaPage
    from thirties.views.day_view import DayView

STYLE = Path(__file__).resolve().parent.parent / "src" / "style.css"
ROUTINE = "Studio opening"


def _cards(group):
    out = []

    def walk(w):
        if hasattr(w, "when_text"):
            out.append(w)
            return
        c = w.get_first_child()
        while c is not None:
            walk(c)
            c = c.get_next_sibling()
    walk(group)
    return out


def _headers(page, key):
    """(the gutter's time, the header's words or None) per card."""
    return [(c.when_text, c.header.label.get_text() if c.header is not None else None) for c in _cards(page.groups[key])]


@unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
class BlockActionTests(unittest.TestCase):

    def setUp(self) -> None:
        self.sched = make_scheduler()
        self.plan, _ = self.sched.build_day_plan(DAY)
        self.plan.spans = [s for s in self.plan.spans if s.is_envelope]
        self.add("a1", "Open the blinds", "09:00", "09:05")
        self.add("a2", "Fill the kettle", "09:05", "09:10")
        self.add("a3", "Sweep the floor", "09:10", "09:30")
        self.add("b1", "Sharpen pencils", "11:00", "11:10")
        self.add("b2", "Water the ferns", "11:10", "11:30")
        self.add("solo", "Post the parcel", "14:00", "14:30")
        self.add("n1", "Mend the kite", "19:00", "19:15")
        self.add("n2", "Oil the hinges", "19:15", "19:30")
        self.add("x1", "Sort the seeds", "20:00", "20:15")
        self.add("x2", "Label jars", "20:15", "20:30")
        set_debug_time(at("19:10"))
        self.addCleanup(set_debug_time, None)
        self.batches, self.singles = [], []
        self.page = AgendaPage(run_tool=lambda name, args: self.singles.append((name, args)) or "ok")
        self.page.run_tools = self.batches.append
        self.page.routine_of = lambda s: ROUTINE if s.id in ("a1", "a2", "a3", "b1") else None

    def add(self, sid, title, start, end, category=SpanCategory.TASK, **kw):
        self.plan.spans.append(EventSpan(sid, title, at(start), at(end), category, **kw))

    def header(self, key, when):
        return next(c for c in _cards(self.page.groups[key]) if c.when_text == when).header

    def test_each_card_with_several_items_has_a_header_and_single_items_do_not(self) -> None:
        self.page.refresh(self.plan, at("19:10"))
        self.assertEqual(_headers(self.page, "behind"),
                         [("9 AM", "Studio opening · all 3"), ("11 AM", "All 2"), ("2 PM", None)])
        self.assertEqual(_headers(self.page, "now"), [("7 PM", "All 2")])
        self.assertEqual(_headers(self.page, "next"), [("8 PM", "All 2"), ("11 PM", None)])  # Sleep: nothing to mark
        done, skip = self.header("behind", "9 AM").buttons
        self.assertEqual((done.get_tooltip_text(), done.get_icon_name()), ("Mark all done", "object-select-symbolic"))
        self.assertEqual((skip.get_tooltip_text(), skip.get_icon_name()), ("Skip all", "window-close-symbolic"))

    def test_the_header_marks_only_its_own_card(self) -> None:
        self.page.refresh(self.plan, at("19:10"))
        self.header("behind", "9 AM").buttons[1].emit("clicked")
        self.assertEqual(self.batches, [[("log_outcome", {"event": i, "status": "skipped"})
                                         for i in ("a1", "a2", "a3")]])
        self.header("next", "8 PM").buttons[0].emit("clicked")
        self.assertEqual(self.batches[-1], [("log_outcome", {"event": i, "status": "done"}) for i in ("x1", "x2")])
        self.assertEqual(self.singles, [])

    def test_done_on_now_carries_the_finish_time_like_a_rows_own_tick(self) -> None:
        self.page.refresh(self.plan, at("19:10"))
        self.header("now", "7 PM").buttons[0].emit("clicked")
        self.assertEqual(self.batches[-1], [("log_outcome", {"event": i, "status": "done", "finished": "7:10 PM"})
                                            for i in ("n1", "n2")])
        tick = next(b for b in _rows_of_type(self.page.groups["now"], Gtk.Button)
                    if b.get_tooltip_text() == "Mark Mend the kite done")
        tick.emit("clicked")
        self.assertEqual(self.singles, [self.batches[-1][0]])
        self.header("now", "7 PM").buttons[1].emit("clicked")
        self.assertEqual(self.batches[-1], [("log_outcome", {"event": i, "status": "skipped"}) for i in ("n1", "n2")])

    def test_without_a_batch_runner_each_goes_through_run_tool(self) -> None:
        self.page.run_tools = None
        self.page.refresh(self.plan, at("19:10"))
        self.header("behind", "11 AM").buttons[1].emit("clicked")
        self.assertEqual(self.singles, [("log_outcome", {"event": i, "status": "skipped"}) for i in ("b1", "b2")])

    def test_rows_with_nothing_to_mark_are_left_out(self) -> None:
        self.add("work-ish", "Coffee with Sam", "21:00", "21:30", SpanCategory.CALENDAR, source="calendar",
                 tentative=True)
        self.add("m1", "Fold towels", "21:00", "21:15")
        self.add("m2", "Charge lamp", "21:15", "21:30")
        self.add("lone", "Tune the ukulele", "22:00", "22:30")
        self.add("invite", "Kite club", "22:00", "22:30", SpanCategory.CALENDAR, source="calendar", tentative=True)
        self.page.refresh(self.plan, at("19:10"))
        self.assertEqual(self.header("next", "9 PM").label.get_text(), "All 2")
        self.assertIsNone(self.header("next", "10 PM"))  # one to mark beside an unanswered invite
        self.header("next", "9 PM").buttons[0].emit("clicked")
        self.assertEqual([a["event"] for _, a in self.batches[-1]], ["m1", "m2"])

    def test_settled_items_and_other_sections_have_no_header(self) -> None:
        for s in self.plan.spans:
            if s.id in ("a1", "a2"):
                s.status = SpanStatus.DONE
        self.page.refresh(self.plan, at("19:10"))
        self.assertEqual(_headers(self.page, "behind"), [("9 AM", None), ("11 AM", "All 2"), ("2 PM", None)])
        self.assertTrue(all(h is None for _, h in _headers(self.page, "done")))
        self.page.refresh(self.plan, None)  # another day: the plan as it stands has nothing to mark
        self.assertTrue(all(h is None for _, h in _headers(self.page, "plan")))

    def test_one_press_settles_the_card_in_the_real_tools(self) -> None:
        from thirties_core.plan_tools import NOT_DONE, PlanTools
        for s in self.plan.spans:
            if not s.is_envelope:
                self.sched.state_db.upsert_span(s)
        plan, pending = self.sched.build_day_plan(DAY)
        tools = PlanTools(plan, pending, self.sched)
        results, redraws = [], []
        view = DayView()

        def run_tools(calls):
            tools.by_hand = True  # as ConversationManager.execute_tool does for the app's own controls
            results.extend(tools.execute(name, args) for name, args in calls)
            tools.by_hand = False
            redraws.append(True)
            view.refresh_plan(tools.day_plan, force=True)
        view.set_actions(lambda name, args: "", None, run_tools=run_tools)
        view.refresh_plan(tools.day_plan)
        card = next(c for c in _cards(view.agenda.groups["behind"]) if c.when_text == "9 AM")
        card.header.buttons[0].emit("clicked")
        self.assertFalse([r for r in results if r.startswith(NOT_DONE)], results)
        self.assertEqual(len(redraws), 1)
        status = {s.id: s.status for s in tools.day_plan.spans}
        self.assertEqual([status[i] for i in ("a1", "a2", "a3")], [SpanStatus.DONE] * 3)
        self.assertEqual([status[i] for i in ("b1", "b2", "solo")], [SpanStatus.PLANNED] * 3)

    def test_the_header_buttons_line_up_over_the_rows_buttons(self) -> None:
        from gi.repository import Gdk
        provider = Gtk.CssProvider()
        provider.load_from_path(str(STYLE))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.addCleanup(Gtk.StyleContext.remove_provider_for_display, Gdk.Display.get_default(), provider)
        self.page.describe = lambda s: "Rinse it first" if s.id in ("a2", "b1", "b2") else ""  # rows that open
        self.page.refresh(self.plan, at("19:10"))
        win = Gtk.Window(child=self.page, default_width=420, default_height=900)
        win.present()
        self.addCleanup(win.destroy)

        def left(widget):
            ok, bounds = widget.compute_bounds(self.page)
            return round(bounds.get_x()) if ok else None

        for when in ("9 AM", "11 AM", "7 PM"):  # a mix, rows that all open, and rows that don't
            key = "now" if when == "7 PM" else "behind"
            card = next(c for c in _cards(self.page.groups[key]) if c.when_text == when)
            self.assertTrue(_iterate_until(lambda: card.header.buttons[0].get_width() > 0))
            for row in card.rows:
                own = {b.get_tooltip_text().rsplit(" ", 1)[1]: b for b in _rows_of_type(row, Gtk.Button)
                       if (b.get_tooltip_text() or "").startswith("Mark ")}
                self.assertEqual((left(card.header.buttons[0]), left(card.header.buttons[1])),
                                 (left(own["done"]), left(own["skipped"])), (when, row.get_title()))
                self.assertLess(left(own["done"]), left(own["skipped"]))


@unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
class RoutineNameTests(unittest.TestCase):
    """The header names a routine by the app's own reading of its note, and only the card pressed is settled."""

    def setUp(self) -> None:
        from tests.test_routines import FIRST, SECOND, RoutineCase
        self.first, self.second = FIRST, SECOND
        self.case = RoutineCase()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.place_the_users_way()

    def test_both_halves_of_a_split_routine_are_named_and_marked_apart(self) -> None:
        from thirties_core.plan_tools import NOT_DONE
        tools = self.case.t
        set_debug_time(at("19:10"))
        results = []
        view = DayView()

        def run_tools(calls):
            tools.by_hand = True
            results.extend(tools.execute(name, args) for name, args in calls)
            tools.by_hand = False
        view.set_actions(lambda name, args: "", None, run_tools=run_tools, routines=tools.assistant.routines.namer)
        view.refresh_plan(tools.day_plan)
        cards = {c.when_text: c for c in _cards(view.agenda.groups["behind"])}
        self.assertEqual(cards["9 AM"].header.label.get_text(), f"Studio opening · all {len(self.first)}")
        self.assertEqual(cards["3 PM"].header.label.get_text(), f"Studio opening · all {len(self.second)}")
        cards["9 AM"].header.buttons[1].emit("clicked")
        self.assertFalse([r for r in results if r.startswith(NOT_DONE)], results)
        status = {s.title: s.status for s in tools.day_plan.spans if not s.is_envelope}
        self.assertEqual({status[t] for t in self.first}, {SpanStatus.SKIPPED})
        self.assertEqual({status[t] for t in self.second}, {SpanStatus.PLANNED})

    def test_a_calendar_event_or_another_item_is_no_routine_step(self) -> None:
        name_of = self.case.t.assistant.routines.namer()
        step = EventSpan("s", "Make coffee", at("09:00"), at("09:30"), SpanCategory.TASK)
        other = EventSpan("o", "Call the bank", at("09:00"), at("09:30"), SpanCategory.TASK, task_id="t_bank")
        meeting = EventSpan("c", "Make coffee", at("09:00"), at("09:30"), SpanCategory.CALENDAR, source="calendar")
        self.assertEqual([name_of(step), name_of(other), name_of(meeting)], ["Studio opening", None, None])


@unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
class WindowBatchTests(unittest.TestCase):
    def test_one_press_redraws_and_syncs_once_and_says_each_refusal_once(self) -> None:
        import importlib
        import sys
        import types
        from unittest import mock

        from thirties_core.plan_tools import NOT_DONE

        class Template:  # the window's template needs the app's compiled resources; the method under test doesn't
            Child = staticmethod(lambda: None)

            def __init__(self, **_kw):
                pass

            def __call__(self, cls):
                return cls

        if "thirties.window" in sys.modules:
            window = sys.modules["thirties.window"].ThirtiesWindow
        else:
            with mock.patch.object(Gtk, "Template", Template):
                window = importlib.import_module("thirties.window").ThirtiesWindow
        results = {"a": "Marked a done.", "b": f"{NOT_DONE}: no such item.", "c": f"{NOT_DONE}: no such item."}
        ran, toasts, redraws, syncs = [], [], [], []
        manager = types.SimpleNamespace(day_plan=None, execute_tool=lambda n, a: ran.append(a) or results[a["event"]])
        fake = types.SimpleNamespace(conv_manager=manager, _local_changes=0, _toast=toasts.append,
                                     _push_sync=lambda: syncs.append(1),
                                     day_view=types.SimpleNamespace(refresh_plan=redraws.append))
        out = window._run_day_tools(fake, [("log_outcome", {"event": e}) for e in "abc"])
        self.assertEqual(out, list(results.values()))
        self.assertEqual([a["event"] for a in ran], ["a", "b", "c"])
        self.assertEqual(toasts, ["no such item."])
        self.assertEqual((len(redraws), len(syncs), fake._local_changes), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
