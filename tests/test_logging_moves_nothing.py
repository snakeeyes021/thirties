"""Logging something done never moves any other item.

Only a request moves things. Saying that two planned items were finished a while back is recorded, with the
finish times said, and leaves the day exactly as it was: nothing pushed later, taken off the
day, or parked for another day. Ending work records it and moves nothing unless a replan is asked for. An invented
morning: two planned items ending before ten, two plain items after them, a fixed block that fills the rest.
"""

import unittest

from tests.fixtures import at
from tests.test_make_way import Case, add, span, times, tools_for
from thirties_core.astronomy import set_debug_time
from thirties_core.models import SpanStatus


def morning():
    t = tools_for(now="08:00")
    add(t, "Kiln check", "9:10 AM", 30)
    add(t, "Sweep the yard", "9:10 AM", 30, alongside=True)
    add(t, "Return the ladder", "10:10 AM", 30)
    add(t, "Pay the invoice", "10:40 AM", 30)
    add(t, "Pottery class", "11:10 AM", 240, fixed=True)  # the rest of the day is taken
    set_debug_time(at("10:53"))
    return t


def others(t, *named):
    skip = {span(t, n).id for n in named}
    return {s.id: (s.title, s.start_dt, s.end_dt, s.status) for s in t.day_plan.spans if s.id not in skip}


class LoggingMovesNothing(Case):

    def test_done_with_said_finish_times_past_the_plan_moves_nothing(self):
        t = morning()
        before = others(t, "Kiln check", "Sweep the yard")
        for title, finished in (("Kiln check", "10:27 AM"), ("Sweep the yard", "10:49 AM")):
            out = t.execute("log_outcome", {"event": title, "status": "done", "finished": finished})
            self.assertTrue(out.startswith("Marked"), out)
            self.assertNotIn("moved", out.lower())
            self.assertEqual(span(t, title).status, SpanStatus.DONE)
        self.assertEqual(others(t, "Kiln check", "Sweep the yard"), before)

    def test_the_finish_time_said_is_still_recorded(self):
        t = morning()
        t.execute("log_outcome", {"event": "Kiln check", "status": "done", "finished": "10:27 AM"})
        self.assertEqual(span(t, "Kiln check").actual_end, at("10:27"))

    def test_partial_and_started_and_finished_move_nothing_either(self):
        t = morning()
        before = others(t, "Kiln check", "Sweep the yard")
        t.execute("log_outcome", {"event": "Kiln check", "status": "partial", "started": "9:10 AM",
                                  "finished": "10:31 AM"})
        t.execute("log_outcome", {"event": "Sweep the yard", "status": "done", "started": "9:20 AM",
                                  "finished": "10:43 AM"})
        self.assertEqual(others(t, "Kiln check", "Sweep the yard"), before)

    def test_a_meal_logged_late_leaves_the_next_meal_alone(self):
        t = tools_for(now="06:30")
        add(t, "Breakfast", "7:20 AM", 30)
        add(t, "Lunch", "12:20 PM", 30)
        lunch = times(t, "Lunch")
        set_debug_time(at("10:57"))
        t.execute("log_outcome", {"event": "Breakfast", "status": "done", "started": "10:20 AM",
                                  "finished": "10:51 AM"})
        t.assistant.settle_moot()
        self.assertEqual(times(t, "Lunch"), lunch)

    def test_a_meal_still_going_leaves_the_next_meal_alone(self):
        t = tools_for(now="06:30")
        add(t, "Breakfast", "10:20 AM", 30)
        add(t, "Lunch", "11:50 AM", 30)
        lunch = times(t, "Lunch")
        set_debug_time(at("10:41"))
        t.execute("still_doing", {"event": "Breakfast"})
        self.assertEqual(times(t, "Lunch"), lunch)

    def test_nothing_goes_to_the_pool_for_a_later_day(self):
        from thirties_core.carry import OpenPool
        t = morning()
        t.execute("log_outcome", {"event": "Kiln check", "status": "done", "finished": "10:27 AM"})
        t.execute("log_outcome", {"event": "Sweep the yard", "status": "done", "finished": "10:49 AM"})
        self.assertEqual(OpenPool(t._state_db).all(), {})


class EndingWorkMovesNothingUnlessAsked(Case):

    def workday(self):
        t = tools_for(now="12:00", work=True)
        add(t, "Return the ladder", "4:10 PM", 60)
        add(t, "Pay the invoice", "6:20 PM", 30)
        set_debug_time(at("17:14"))
        t.user_message = "finished the shift"
        return t

    def test_the_tool_records_and_moves_nothing_by_default(self):
        t = self.workday()
        before = others(t, "Work")
        out = t.execute("log_day_times", {"work_ended": "5:07 PM"})
        self.assertIn("finished work 5:07 PM", out)
        self.assertNotIn("Moved along", out)
        self.assertEqual(others(t, "Work"), before)

    def test_with_the_flag_the_day_follows_work(self):
        t = self.workday()
        before = others(t, "Work")
        out = t.execute("log_day_times", {"work_ended": "5:07 PM", "replan": True})
        self.assertIn("Moved along after work", out)
        self.assertNotEqual(others(t, "Work"), before)

    def test_the_flag_is_read_as_a_flag(self):
        t = self.workday()
        before = others(t, "Work")
        t.execute("log_day_times", {"work_ended": "5:07 PM", "replan": "false"})
        self.assertEqual(others(t, "Work"), before)


if __name__ == "__main__":
    unittest.main()
