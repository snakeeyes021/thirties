"""Things added for today get a real time; "If there's time" holds only what the user asked to leave untimed, and
nothing else ever: a full day moves its lowest item on instead (if_time.py, full_day.py). Fixtures are invented."""

import unittest
from datetime import timedelta
from unittest.mock import patch

from tests.fixtures import DAY, at, line_with
from tests.test_today import TodayTestCase
from thirties_core import if_time
from thirties_core.astronomy import set_debug_time
from thirties_core.models import SpanStatus


class WordingTest(unittest.TestCase):
    def test_the_plainest_words_are_a_fast_yes(self):
        for said in ("call the plumber if there's time", "if I get to it, water the ferns", "no rush, sometime today",
                     "don't schedule it", "squeeze it in if you can", "put the gutters on deck", "pencil in a walk",
                     "whenever today is fine"):
            self.assertTrue(if_time.asked_untimed(said), said)
        for said in ("add call the plumber for today", "I need to water the ferns today", "time to go", None, ""):
            self.assertFalse(if_time.asked_untimed(said), said)


class Base(TodayTestCase):
    def say(self, message, tool, args):
        self.t.user_message = message
        try:
            return self.t.execute(tool, args)
        finally:
            self.t.user_message = None

    def span(self, title):
        return next((s for s in self.t.day_plan.spans if s.title == title and s.status == SpanStatus.PLANNED), None)


class AddedTodayTest(Base):
    def test_anything_added_for_today_gets_a_time_at_once(self):
        out = self.say("add water the ferns today", "add_to_today", {"items": ["Water the ferns"]})
        ferns = self.span("Water the ferns")
        self.assertIsNotNone(ferns)
        self.assertGreaterEqual(ferns.start_dt, at("10:00"))
        self.assertIn(f"Water the ferns at ", out)
        self.assertEqual(self.body("n_today"), "- [ ] Water the ferns\n")
        others = [s for s in self.t.day_plan.spans if s is not ferns and s.status == SpanStatus.PLANNED
                  and not s.is_envelope and s.start_dt < ferns.end_dt and s.end_dt > ferns.start_dt]
        self.assertEqual(others, [])  # in free time, never on top of something

    def test_asked_untimed_it_goes_under_if_theres_time_with_no_time(self):
        out = self.say("water the ferns if there's time", "add_to_today", {"items": ["Water the ferns"]})
        self.assertIsNone(self.span("Water the ferns"))
        self.assertEqual(self.body("n_today"), "## If there's time\n- [ ] Water the ferns\n")
        self.assertIn("If there's time", out)
        # a later timed thing goes above the section, never under it
        self.say("and fix the gate today", "add_to_today", {"items": ["Fix the gate"]})
        self.assertEqual(self.body("n_today"), "- [ ] Fix the gate\n## If there's time\n- [ ] Water the ferns\n")
        self.assertIsNotNone(self.span("Fix the gate"))

    def test_a_full_day_doubles_up_then_moves_an_item_on_never_into_the_section(self):
        with patch("thirties_core.if_time.first_slot", return_value=None):
            out = self.say("fix the gate today", "add_to_today", {"items": ["Fix the gate"]})
        self.assertIn("alongside another item", out)
        with patch("thirties_core.if_time.first_slot", return_value=None), \
                patch("thirties_core.if_time.doubled_slot", return_value=None):
            out = self.say("and oil the hinges today", "add_to_today", {"items": ["Oil the hinges"]})
        line_with(out, "No room today", "goes to")
        self.assertNotIn("If there's time", out)
        self.assertEqual(if_time.items(self.api.notes["n_today"]), [])

    def test_with_several_items_the_plain_words_never_decide_for_the_others(self):
        said = "true the spare wheel today; lube the chains if there's time"
        out = self.say(said, "add_to_today", {"items": ["True the spare wheel", "Lube the chains"]})
        self.assertIsNotNone(self.span("True the spare wheel"))  # no flag: each gets its time
        self.assertIsNotNone(self.span("Lube the chains"))
        self.assertEqual(if_time.items(self.api.notes["n_today"]), [])
        self.assertNotIn("If there's time", out)

    def test_one_at_a_time_the_plain_words_count_only_for_their_own_item(self):
        said = "true the spare wheel today; lube the chains if there's time"
        self.say(said, "add_to_today", {"items": ["True the spare wheel"]})
        self.say(said, "add_to_today", {"items": ["Lube the chains"]})
        self.assertIsNotNone(self.span("True the spare wheel"))
        self.assertIsNone(self.span("Lube the chains"))
        self.assertEqual(if_time.items(self.api.notes["n_today"]), ["Lube the chains"])

    def test_the_models_call_puts_it_in_the_section(self):
        out = self.say("the hinges can wait for a quiet stretch", "add_to_today",
                       {"items": ["Oil the hinges"], "only_if_time": True})
        self.assertIsNone(self.span("Oil the hinges"))
        self.assertEqual(if_time.items(self.api.notes["n_today"]), ["Oil the hinges"])
        line_with(out, "Oil the hinges", "If there's time")

    def test_nothing_else_lands_in_the_section(self):
        from thirties_core.day_lists import pencilled_in
        from thirties_core.full_day import settle_loose
        self.say("water the ferns if there's time", "add_to_today", {"items": ["Water the ferns"]})
        body = self.api.notes["n_today"]["body"]
        self.api.notes["n_today"]["body"] = "- [ ] Sweep the porch\n" + body  # added by hand above the section
        self.assertEqual(pencilled_in(self.t.assistant), ["Sweep the porch"])  # the section is its own
        said = settle_loose(self.t.assistant)
        self.assertIsNotNone(self.span("Sweep the porch"))
        line_with("\n".join(said), "Sweep the porch", "today's plan at")
        self.assertIsNone(self.span("Water the ferns"))  # the section's item keeps no time
        self.assertEqual(if_time.items(self.api.notes["n_today"]), ["Water the ferns"])

    def test_something_already_scheduled_keeps_its_time(self):
        self.say("bank at 3", "add_event", {"title": "Call the bank", "start": "3:00 PM", "duration": "30 min",
                                            "task_id": "t_bank"})
        self.say("put the bank on today", "add_to_today", {"items": ["Call the bank"]})
        spans = [s for s in self.t.day_plan.spans if s.title == "Call the bank"]
        self.assertEqual([s.start_dt for s in spans], [at("15:00")])

    def test_the_schedule_says_if_theres_time_after_the_day(self):
        self.say("fix the gate today", "add_to_today", {"items": ["Fix the gate"]})
        self.say("water the ferns, no rush", "add_to_today", {"items": ["Water the ferns"]})
        text = self.t.execute("show_schedule", {"whole_day": True})
        self.assertIn("Fix the gate", text.split("If there's time:")[0])
        self.assertTrue(text.rstrip().endswith("If there's time:\nWater the ferns"), text)


class ActionsTest(Base):
    def setUp(self):
        super().setUp()
        self.say("call the bank and water the ferns if there's time", "add_to_today",
                 {"items": ["Call the bank", "Water the ferns"], "only_if_time": True})

    def test_schedule_it_puts_it_in_the_next_gap_and_out_of_the_section(self):
        out = self.t.execute("if_there_is_time", {"item": "Water the ferns", "action": "schedule"})
        self.assertIn("Water the ferns is on the plan at", out)
        self.assertIsNotNone(self.span("Water the ferns"))
        self.assertEqual(if_time.items(self.api.notes["n_today"]), ["Call the bank"])
        self.assertIn("- [ ] Water the ferns", self.body("n_today"))

    def test_schedule_it_at_a_time_the_user_picks(self):
        self.t.execute("if_there_is_time", {"item": "Water the ferns", "action": "schedule", "time": "5:30 PM"})
        self.assertEqual(self.span("Water the ferns").start_dt, at("17:30"))

    def test_done_ticks_it(self):
        self.t.execute("if_there_is_time", {"item": "Water the ferns", "action": "done"})
        self.assertIn("- [x] Water the ferns", self.body("n_today"))

    def test_tomorrow_puts_it_on_tomorrows_list(self):
        from thirties_core.day_lists import AheadLists
        self.t.execute("if_there_is_time", {"item": "Water the ferns", "action": "tomorrow"})
        self.assertNotIn("Water the ferns", self.body("n_today"))
        self.assertEqual([r["title"] for r in AheadLists(self.sched.state_db).for_day(DAY + timedelta(days=1))],
                         ["Water the ferns"])

    def test_later_this_week_and_drop_leave_the_home_list_alone(self):
        from thirties_core.carry import OpenPool
        self.t.execute("if_there_is_time", {"item": "Water the ferns", "action": "week"})
        self.t.execute("if_there_is_time", {"item": "Call the bank", "action": "drop"})
        pool = OpenPool(self.sched.state_db).all()
        self.assertEqual(pool["water the ferns"]["horizon"], "week")
        self.assertEqual(pool["call the bank"]["horizon"], "dropped")
        self.assertIn("- [ ] Call the bank", self.body("n_errands"))  # a drop never touches its own list
        self.assertEqual(if_time.items(self.api.notes["n_today"]), [])

    def test_skip_removes_from_today_without_deferring_or_dropping(self):
        from thirties_core.carry import OpenPool
        from thirties_core.day_lists import AheadLists
        out = self.t.execute("if_there_is_time", {"item": "Call the bank", "action": "skip"})
        self.assertIn("off today's", out)
        self.assertNotIn("Call the bank", self.body("n_today"))
        self.assertIn("- [ ] Call the bank", self.body("n_errands"))  # home list untouched
        self.assertEqual(AheadLists(self.sched.state_db).for_day(DAY + timedelta(days=1)), [])
        self.assertNotIn("call the bank", OpenPool(self.sched.state_db).all())

    def test_only_items_in_the_section(self):
        self.assertTrue(self.t.execute("if_there_is_time", {"item": "Buy stamps", "action": "done"}).startswith(
            "NOT_DONE"))

    def test_past_unmarked_planned_item_stays_out_of_if_there_is_time(self):
        """An ended unmarked span is excluded from open_items and text_for."""
        from thirties_core.models import EventSpan, SpanCategory, SpanStatus
        # Leave a stale open copy under "## If there's time" while its planned slot is in the past and unmarked.
        self.api.notes["n_today"]["body"] = "## If there's time\n- [ ] Tune cello\n- [ ] Water the ferns\n"
        past = EventSpan("tune-1", "Tune cello", at("13:00"), at("13:30"), SpanCategory.TASK,
                         status=SpanStatus.PLANNED)
        self.t.day_plan.spans.append(past)
        self.sched.state_db.upsert_span(past)
        set_debug_time(at("14:00"))  # slot has ended; span is now Not marked yet
        self.assertNotIn("Tune cello", if_time.open_items(self.t.assistant))
        self.assertIn("Water the ferns", if_time.open_items(self.t.assistant))
        self.assertNotIn("Tune cello", if_time.text_for(self.t.assistant))


class GapTest(Base):
    """A real gap: a notice being sent anyway may name one item; never a message of its own, never twice a gap."""

    def setUp(self):
        super().setUp()
        self.say("water the ferns and oil the hinges if there's time", "add_to_today",
                 {"items": ["Water the ferns", "Oil the hinges"], "only_if_time": True})

    def test_one_item_per_gap_each_named_once(self):
        free = [(at("16:00"), at("18:00"))]
        with patch.object(type(self.t), "open_windows", lambda _self, after=None, before=None: free):
            first = if_time.gap_line(self.t.assistant, at("16:00"))
            again = if_time.gap_line(self.t.assistant, at("16:10"))
        self.assertEqual(first, "Free until 6:00 PM; if there's time: Water the ferns.")
        self.assertEqual(again, "")  # this gap has had its line
        later = [(at("19:00"), at("20:00"))]
        with patch.object(type(self.t), "open_windows", lambda _self, after=None, before=None: later):
            self.assertIn("Oil the hinges", if_time.gap_line(self.t.assistant, at("19:00")))
        last = [(at("21:00"), at("22:00"))]
        with patch.object(type(self.t), "open_windows", lambda _self, after=None, before=None: last):
            self.assertEqual(if_time.gap_line(self.t.assistant, at("21:00")), "")  # each named once

    def test_no_gap_no_line(self):
        with patch.object(type(self.t), "open_windows", lambda _self, after=None, before=None: [(at("16:00"), at("16:20"))]):
            self.assertEqual(if_time.gap_line(self.t.assistant, at("16:00")), "")

    def test_the_line_rides_on_a_notice_and_never_alone(self):
        from types import SimpleNamespace
        from thirties_core.background import BackgroundService
        sent = []
        service = BackgroundService(self.sched.config, lambda title, text, kind: sent.append((kind, text)),
                                    scheduler=self.sched, joplin_engine=self.services.joplin,
                                    inference_engine=None, sync_engine=SimpleNamespace(sync=lambda: None))
        service.manager = lambda: SimpleNamespace(tools=self.t, day_plan=self.t.day_plan)
        free = [(at("16:00"), at("18:00"))]
        with patch.object(type(self.t), "open_windows", lambda _self, after=None, before=None: free):
            service.send("👋 Since 3:00 PM: did you get to Fix the gate?", "checkin", now=at("16:00"))
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][1].endswith("if there's time: Water the ferns."), sent[0][1])


class DayEndTest(Base):
    def test_whats_left_goes_to_the_morning_as_this_week(self):
        from thirties_core.carry import settle
        from thirties_core.plan_tools import PlanTools
        self.say("water the ferns if there's time", "add_to_today", {"items": ["Water the ferns"]})
        with self.sched.state_db._get_connection() as conn:  # it went on an earlier day
            conn.execute("UPDATE sync_meta SET value = '[]' WHERE key LIKE 'today_added:%'")
        set_debug_time(at("09:00", 1))
        plan, pending = self.sched.build_day_plan(DAY + timedelta(days=1))
        t2 = PlanTools(plan, pending, self.sched, services=self.services)
        out = settle(t2.assistant, DAY + timedelta(days=1))
        rec = next(p for p in out["pool_items"] if p["title"] == "Water the ferns")
        self.assertEqual(rec["horizon"], "week")


if __name__ == "__main__":
    unittest.main()
