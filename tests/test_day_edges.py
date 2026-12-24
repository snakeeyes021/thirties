"""An early-morning time is that morning's, never the next one's unsaid, and nothing leaves the day unseen.

The day's canvas in these tests runs from 7:00 AM to 7:00 AM the next morning. Up at 6:40, the user asks for the walk
at 6:15: it goes to this morning, and the day reaches back to hold it. (tests/test_early_morning.py has the rest.)
"""

from tests.fixtures import DAY, at
from tests.test_routines import RoutineCase
from thirties_core.astronomy import set_debug_time
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.plan_tools import NOT_DONE


class EdgeCase(RoutineCase):
    def setUp(self):
        super().setUp()
        set_debug_time(at("06:40"))
        out = self.t.execute("add_event", {"title": "Walk the dog", "start": "7:00 AM", "duration": "30 minutes"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.walk = self.spans(self.t, "Walk the dog")[0]

    def said(self, message, tool, args):
        self.t.user_message = message
        try:
            return self.t.execute(tool, args)
        finally:
            self.t.user_message = None

    def stored(self, title):
        return [s for s in self.sched.state_db.get_spans_between(at("04:00"), at("20:00", 1)) if s.title == title]


class TestThisMorningBeforeThePlan(EdgeCase):
    def test_moving_it_to_an_early_time_is_this_morning(self):
        out = self.said("walk is at 6:15, now", "update_event", {"event": self.walk.id, "start": "6:15 AM"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertNotIn("tomorrow", out)
        self.assertEqual(self.walk.start_dt, at("06:15"))
        self.assertIn(self.walk, self.t.day_plan.spans_in_view())

    def test_put_on_tomorrow_it_goes_there(self):
        set_debug_time(at("07:20"))
        out = self.said("walk at 6:15 tomorrow instead", "update_event",
                        {"event": self.walk.id, "start": "6:15 AM", "to_day": "tomorrow"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertEqual(self.sched.state_db.get_span(self.walk.id).start_dt, at("06:15", 1))
        out = self.said("feed the cat at 6:30 tomorrow", "add_event",
                        {"title": "Feed the cat", "start": "6:30 AM", "duration": "15 minutes", "day": "tomorrow"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertEqual([s.start_dt for s in self.stored("Feed the cat")], [at("06:30", 1)])

    def test_a_word_about_tomorrow_never_changes_the_day_that_was_asked_for(self):
        """The day is the assistant's choice (day, to_day): the message's words don't rewrite it (docs/THE_LINE.md)."""
        words = "stretch and walk at 6:30, set up the studio then too, and remind me about the ferns tomorrow"
        for tool, args, title in (
                ("add_event", {"title": "Stretch", "start": "6:30 AM", "duration": "30 minutes"}, "Stretch"),
                ("update_event", {"event": self.walk.id, "start": "6:30 AM"}, "Walk the dog"),
                ("put_routine", {"routine": "Studio opening",
                                 "parts": [{"start": "6:30 AM", "items": ["Feed the fish"]}]}, "Feed the fish")):
            with self.subTest(tool=tool):
                out = self.said(words, tool, args)
                self.assertFalse(out.startswith(NOT_DONE), out)
                self.assertEqual([s.start_dt for s in self.stored(title)], [at("06:30")])

    def test_in_the_evening_an_early_time_has_gone_by_and_never_becomes_tomorrow(self):
        set_debug_time(at("21:00"))
        out = self.said("put the walk at 6:15", "update_event", {"event": self.walk.id, "start": "6:15 AM"})
        self.assertTrue(out.startswith(NOT_DONE), out)
        self.assertIn("tomorrow morning (Friday)", out)  # what to do if that's what they mean
        self.assertEqual(self.walk.start_dt, at("07:00"))

    def test_adding_at_this_mornings_time_puts_it_there(self):
        out = self.said("feeding the cat at 6:30", "add_event",
                        {"title": "Feed the cat", "start": "6:30 AM", "duration": "15 minutes"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertEqual([s.start_dt for s in self.spans(self.t, "Feed the cat")], [at("06:30")])

    def test_done_this_morning_is_recorded_this_morning(self):
        set_debug_time(at("06:55"))
        out = self.said("fed the cat at 6:30", "add_event", {"title": "Feed the cat", "start": "6:30 AM",
                                                             "duration": "15 minutes", "happened": True})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertIn("this morning", out)
        stored = [s for s in self.sched.state_db.get_spans_between(at("06:00"), at("07:00")) if s.title == "Feed the cat"]
        self.assertEqual(len(stored), 1)
        self.assertEqual((stored[0].start_dt, stored[0].status), (at("06:30"), SpanStatus.DONE))
        from thirties_core.messages import whole_day_lines  # on the day's record, in its block; the plan starts at 7
        self.assertTrue(any(l.startswith("6:30 AM") and "Feed the cat" in l for l in whole_day_lines(self.t.day_plan)))
        self.assertIn("Feed the cat", [s.title for s in self.t.day_plan.spans_in_view()])
        self.assertEqual((self.t.day_plan.day_start, self.t.day_plan.begins), (at("07:00"), at("06:30")))


class TestNothingLeavesTheDayUnseen(EdgeCase):
    def test_a_shift_off_the_start_of_the_day_is_refused(self):
        out = self.said("walk four hours earlier", "update_event", {"event": self.walk.id, "shift": "-240 minutes"})
        self.assertTrue(out.startswith(NOT_DONE), out)
        self.assertIn("drop off", out)
        self.assertIn("Walk the dog", self.t.execute("show_schedule", {}))

    def test_the_duplicate_check_sees_the_same_day_as_the_schedule(self):
        stray = EventSpan("stray-1", "Water the ferns", at("02:00"), at("02:30"), SpanCategory.ACTIVITY)
        self.t.day_plan.spans.append(stray)  # off this day's plan, though still held
        self.assertNotIn("Water the ferns", self.t.execute("show_schedule", {}))
        out = self.said("water the ferns at 8", "add_event",
                        {"title": "Water the ferns", "start": "8:00 AM", "duration": "30 minutes"})
        self.assertFalse(out.startswith(NOT_DONE), out)  # not "already planned" by an item the schedule doesn't show
        self.assertIn("Water the ferns", self.t.execute("show_schedule", {}))


