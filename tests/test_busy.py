"""The spinners that show the app is working: on the pressed button until its background action ends, and in
the chat while a reply is on its way.

Run with ``python3 tests/headless.py -m unittest tests.test_busy``; skipped anywhere else. Test data is invented.
"""

from __future__ import annotations

import functools
import threading
import types
import unittest
import unittest.mock

from tests.fixtures import DAY, at, make_scheduler
from tests.test_gui import GTK, _iterate_until, _walk
from thirties_core.astronomy import set_debug_time
from thirties_core.conversation import ConversationManager
from thirties_core.inference import MockInferenceEngine
from thirties_core.models import SpanCategory

if GTK:
    from tests.test_gui import Adw, Gtk  # noqa: F401  (the package symlink is set up there)
    from thirties.views import busy
    from thirties.views.chat_panel import ChatPanel
    from thirties.views.day_view import DayView
    # the window's template is compiled only by the app's build: the class without it has the same methods
    fake = unittest.mock.MagicMock(side_effect=lambda **_: (lambda cls: cls))
    with unittest.mock.patch.object(Gtk, "Template", fake):
        from thirties.window import ThirtiesWindow


class Manager:
    """An assistant whose turn lasts until ``release`` is set."""

    brain_name = "frontier"
    tools = None
    brain = types.SimpleNamespace(inference_engine=MockInferenceEngine())

    def __init__(self, plan, fail: bool = False) -> None:
        self.day_plan, self.fail, self.release = plan, fail, threading.Event()

    def run_directive(self, instruction, **_kw):
        self.release.wait(10)
        if self.fail:
            raise RuntimeError("no connection")
        return True, ""

    def refresh(self) -> None:
        pass


@unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
class ButtonSpinnerTests(unittest.TestCase):

    def setUp(self) -> None:
        self.sched = make_scheduler()
        self.plan, _ = self.sched.build_day_plan(DAY)
        set_debug_time(at("10:10"))
        self.addCleanup(set_debug_time, None)
        patcher = unittest.mock.patch("thirties_core.agent_demo.for_manager", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def window(self, fail: bool = False, planned: bool = True, items=("Oil the hinges",), leftovers=()):
        """The window's request and background methods over a real DayView."""
        view = DayView()
        view.set_today(DAY)
        win = types.SimpleNamespace(
            day_view=view, conv_manager=Manager(self.plan, fail), config=self.sched.config,
            core=types.SimpleNamespace(service=None), _directive_busy=False, _local_changes=0, toasts=[],
            chat_panel=types.SimpleNamespace(is_busy=False, after_store_refresh=lambda: None),
            _push_sync=lambda: None)
        win._toast = win.toasts.append
        for name in ("_run_background_directive", "_request_plan_today", "_request_replan",
                     "_request_schedule_item", "_request_decide_today"):
            setattr(win, name, functools.partial(getattr(ThirtiesWindow, name), win))
        view.set_actions(lambda name, args: "", win._request_replan, on_schedule_item=win._request_schedule_item,
                         on_decide_today=win._request_decide_today, on_plan_today=win._request_plan_today)
        view.agenda.day_planned = lambda: planned
        view.agenda.read_tool = lambda name, args: "".join(
            f"\n- {t}" for t in items) if name == "if_there_is_time_items" else ""
        view.before.rows_provider = lambda: {"keep": list(leftovers), "drop": [], "archive": []}
        view.refresh_plan(self.plan)
        self.addCleanup(win.conv_manager.release.set)
        return win

    def finish(self, win) -> None:
        win.conv_manager.release.set()
        self.assertTrue(_iterate_until(lambda: not win._directive_busy))

    def check(self, win, button_of, press=None) -> None:
        """Press, see the spinner through a redraw of every page, then see it gone once the turn ends."""
        (press or (lambda: button_of().emit("clicked")))()
        self.assertTrue(win._directive_busy)
        for _ in range(2):
            button = button_of()
            self.assertTrue(busy.is_busy(button))
            self.assertFalse(button.get_sensitive())
            self.assertTrue(any(isinstance(w, Adw.Spinner) for w in _walk(button)))
            win.day_view.refresh_plan(self.plan, force=True)
        self.finish(win)
        self.assertFalse(busy.is_busy(button_of()))
        self.assertFalse(any(isinstance(w, Adw.Spinner) for w in _walk(button_of())))
        self.assertTrue(button_of().get_sensitive())

    def test_plan_today(self) -> None:
        for fail in (False, True):
            with self.subTest(fail=fail):
                win = self.window(fail, planned=False)
                self.check(win, lambda: win.day_view.agenda.plan_today_btn)
                self.assertEqual(win.day_view.agenda.plan_today_btn.get_label(), "Plan today")

    def test_replan(self) -> None:
        for fail in (False, True):
            with self.subTest(fail=fail):
                win = self.window(fail)
                self.check(win, lambda: win.day_view.agenda.replan_btn)
                self.assertEqual(win.day_view.agenda.replan_btn.get_label(), "Replan")

    def test_schedule_it_on_the_agenda_and_the_timeline(self) -> None:
        for fail in (False, True):
            with self.subTest(fail=fail):
                win = self.window(fail)
                row = lambda: win.day_view.agenda.if_time_rows["Oil the hinges"][1]  # noqa: E731
                chip = lambda: win.day_view.timeline.untimed_chips["Oil the hinges"]  # noqa: E731
                row().emit("clicked")
                self.assertTrue(busy.is_busy(chip()))
                self.assertFalse(chip().actions["schedule"].get_sensitive())
                self.assertTrue(chip().get_sensitive())
                win.day_view.refresh_plan(self.plan, force=True)
                self.assertTrue(busy.is_busy(row()))
                self.assertTrue(busy.is_busy(chip()))
                self.finish(win)
                self.assertFalse(busy.is_busy(row()))
                self.assertFalse(busy.is_busy(chip()))
                self.assertEqual(chip().get_label(), "Oil the hinges")
                self.assertTrue(chip().actions["schedule"].get_sensitive())

    def test_before_today_accept_and_decide(self) -> None:
        leftover = {"title": "File the permit", "when": "today", "at": None, "why": ""}
        for pressed, fail in (("accept", False), ("decide", True)):
            with self.subTest(pressed=pressed):
                win = self.window(fail, leftovers=[leftover])
                before = win.day_view.before
                press = None
                if pressed == "decide":
                    press = lambda: before.decide_menus["File the permit"]["presets"]["today"].emit("clicked")  # noqa
                self.check(win, lambda: before.buttons[("File the permit", pressed)], press)
                label = "Accept" if pressed == "accept" else "Decide"
                self.assertEqual(before.buttons[("File the permit", pressed)].get_label(), label)

    def test_work_done_replan_keeps_its_button_until_the_replan_is_in(self) -> None:
        set_debug_time(at("16:40"))
        for fail in (False, True):
            with self.subTest(fail=fail):
                self.sched = make_scheduler()
                plan = self.plan = self.sched.build_day_plan(DAY)[0]
                win = self.window(fail)
                work = next(s for s in plan.spans if s.category == SpanCategory.WORK)

                def record(name, args):  # the finish recorded and redrawn, as the window's run tool does
                    work.actual_end, work.time_source = at("16:40"), "reported"
                    win.day_view.refresh_plan(plan, force=True)
                    return "Recorded: finished work 4:40 PM."
                win.day_view.run_tool = record
                agenda = win.day_view.agenda
                agenda.work_replan_btn.emit("clicked")
                for _ in range(2):
                    self.assertTrue(busy.is_busy(agenda.work_replan_btn))
                    self.assertIsNone(agenda.work_btn.get_parent())  # no second "Finished work" on the row
                    win.day_view.refresh_plan(plan, force=True)
                self.finish(win)
                self.assertIsNone(agenda.work_replan_btn)

    def test_a_refused_press_shows_no_spinner(self) -> None:
        win = self.window()
        win.chat_panel.is_busy = True
        win.day_view.agenda.replan_btn.emit("clicked")
        self.assertFalse(busy.is_busy(win.day_view.agenda.replan_btn))

    def test_a_failed_note_still_takes_the_spinner_off(self) -> None:
        win = self.window()
        win.conv_manager.run_directive = lambda *a, **k: (True, "Moved two things.")
        with unittest.mock.patch("thirties_core.conversation.deliver_action_note", side_effect=OSError("disk")), \
                unittest.mock.patch("threading.excepthook"):
            win.day_view.agenda.replan_btn.emit("clicked")
            self.assertTrue(_iterate_until(lambda: not win._directive_busy))
        self.assertFalse(busy.is_busy(win.day_view.agenda.replan_btn))


@unittest.skipUnless(GTK, "GTK 4 / libadwaita or a display is not available")
class ChatSpinnerTests(unittest.TestCase):

    def setUp(self) -> None:
        self.sched = make_scheduler()
        set_debug_time(at("19:10"))
        self.addCleanup(set_debug_time, None)

    def manager(self, release: threading.Event, fail: bool = False) -> ConversationManager:
        plan, pending = self.sched.build_day_plan(DAY)
        manager = ConversationManager(plan, [], pending, self.sched, inference_engine=MockInferenceEngine(),
                                      active_notes=[])
        send = manager.send_user_message

        def held(text, **kw):
            release.wait(10)
            if fail:
                raise RuntimeError("no connection")
            return send(text, **kw)
        manager.send_user_message = held
        self.addCleanup(release.set)
        return manager

    @staticmethod
    def spinners(panel) -> int:
        return sum(isinstance(w, Adw.Spinner) for w in _walk(panel.messages_box))

    def test_thinking_until_the_reply_or_the_failure(self) -> None:
        for fail in (False, True):
            with self.subTest(fail=fail):
                release = threading.Event()
                panel = ChatPanel(self.manager(release, fail))
                self.assertEqual(self.spinners(panel), 0)
                panel.send_user_text("Plan my evening")
                self.assertEqual(self.spinners(panel), 1)
                panel.after_store_refresh()
                self.assertEqual(self.spinners(panel), 1)
                release.set()
                self.assertTrue(_iterate_until(lambda: not panel.is_busy))
                self.assertEqual(self.spinners(panel), 0)

    def test_the_day_reopened_mid_reply_is_still_thinking(self) -> None:
        release = threading.Event()
        panel = ChatPanel(self.manager(release))
        panel.send_user_text("Plan my evening")
        panel.set_conversation_manager(self.manager(release))
        self.assertEqual(self.spinners(panel), 1)
        release.set()
        self.assertTrue(_iterate_until(lambda: not panel.is_busy))
        self.assertEqual(self.spinners(panel), 0)
