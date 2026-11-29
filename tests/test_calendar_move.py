"""A calendar event the user asks to move to another day moves there on their plan; the calendar is never written.

The user's calendar events can be flexible: asked to move one to another day, the occurrence leaves its own day on
the plan and a copy of it, the user's own item, goes on the day asked. Moved back to its own day, the calendar's
occurrence returns. On invented events only.
"""

from unittest import mock

from tests.fixtures import DAY, at, event
from tests.test_conversation import ConversationTestCase, reply
from thirties_core.calendar_engine import CalendarEvent, series_key
from thirties_core.calendar_move import MOVED
from thirties_core.plan_tools import NOT_DONE

FIRST, NEXT_WEEK = "glaze-uid@1001", "glaze-uid@1008"  # two occurrences of one weekly series


class MoveCase(ConversationTestCase):
    def setUp(self):
        super().setUp()
        self.events = [event(FIRST, "10:20", "11:35", "Glaze workshop"),
                       CalendarEvent(id=NEXT_WEEK, summary="Glaze workshop", start_dt=at("10:20", 7),
                                     end_dt=at("11:35", 7))]
        self.manager = self.make_manager(events=self.events)
        self.t = self.manager.tools
        self.db = self.manager.scheduler.state_db

    def move(self, **args):
        return self.t.execute("update_event", {"event": "Glaze workshop", **args})

    def workshop(self, plan):
        return [s for s in plan.spans if s.title == "Glaze workshop"]

    def built(self, offset):
        return self.manager.scheduler.build_day_plan(DAY.fromordinal(DAY.toordinal() + offset))[0]


class TestToAnotherDay(MoveCase):
    def test_it_leaves_today_and_is_on_tomorrow_at_its_own_time(self):
        out = self.move(to_day="tomorrow")
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertEqual(self.workshop(self.manager.day_plan), [])
        self.assertEqual(self.workshop(self.built(0)), [])  # built again, it stays off today
        [copy] = self.workshop(self.built(1))
        self.assertEqual((copy.start_dt, copy.end_dt), (at("10:20", 1), at("11:35", 1)))
        self.assertEqual(copy.source, "user")
        self.assertEqual(copy.source_event_id, FIRST)  # linked to the occurrence it came from
        self.assertFalse(self.t._is_fixed(copy))

    def test_the_answer_says_the_calendar_still_has_it_on_its_own_day(self):
        out = self.move(to_day="tomorrow")
        self.assertIn("Glaze workshop is now on Friday, October 16, 10:20 AM – 11:35 AM, on the user's plan", out)
        self.assertIn("The calendar itself keeps it on Thursday, October 15.", out)

    def test_a_start_given_is_where_it_lands(self):
        self.move(to_day="tomorrow", start="1:25 PM")
        [copy] = self.workshop(self.built(1))
        self.assertEqual((copy.start_dt, copy.end_dt), (at("13:25", 1), at("14:40", 1)))

    def test_the_calendar_is_never_written(self):
        engine = self.manager.scheduler.calendar_engine
        with mock.patch.object(engine, "add_event") as added:
            self.move(to_day="tomorrow")
        added.assert_not_called()
        self.assertEqual([(e.id, e.start_dt, e.end_dt) for e in engine.events],
                         [(FIRST, at("10:20"), at("11:35")), (NEXT_WEEK, at("10:20", 7), at("11:35", 7))])

    def test_only_this_occurrence_moves(self):
        self.move(to_day="tomorrow")
        decisions = self.db.get_event_decisions()
        self.assertEqual(decisions.get(FIRST), MOVED)
        self.assertNotIn(NEXT_WEEK, decisions)
        self.assertNotIn(series_key(FIRST), decisions)
        [later] = self.workshop(self.built(7))
        self.assertEqual((later.source, later.start_dt), ("calendar", at("10:20", 7)))

    def test_a_shift_is_still_refused(self):
        out = self.move(shift="+45 minutes")
        self.assertTrue(out.startswith(NOT_DONE), out)
        self.assertEqual(len(self.workshop(self.manager.day_plan)), 1)


class TestOtherDevices(MoveCase):
    def test_the_move_syncs_like_a_decline(self):
        from tests.fixtures import make_scheduler
        self.move(to_day="tomorrow")
        [record] = [r for r in self.db.get_event_decision_records() if r["event_id"] == FIRST]
        other = make_scheduler(list(self.events))
        self.assertTrue(other.state_db.merge_event_decision(record))
        self.assertFalse(other.state_db.merge_event_decision(record))
        plan, _ = other.build_day_plan(DAY)
        self.assertEqual(self.workshop(plan), [])


class TestBackHome(MoveCase):
    def test_moved_back_the_calendars_own_returns(self):
        self.move(to_day="tomorrow")
        [copy] = self.workshop(self.t.plan_for("tomorrow"))
        out = self.t.execute("update_event", {"event": copy.id, "day": "tomorrow", "to_day": "today"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertIn("is again on Thursday, October 15, 10:20 AM – 11:35 AM", out)
        [home] = self.workshop(self.manager.day_plan)
        self.assertEqual((home.source, home.start_dt), ("calendar", at("10:20")))
        self.assertEqual([s.source for s in self.workshop(self.built(0))], ["calendar"])
        self.assertEqual(self.workshop(self.built(1)), [])
        self.assertNotEqual(self.db.get_event_decisions().get(FIRST), MOVED)

    def test_the_copy_to_yet_another_day_is_an_ordinary_move(self):
        self.move(to_day="tomorrow")
        [copy] = self.workshop(self.t.plan_for("tomorrow"))
        out = self.t.execute("update_event", {"event": copy.id, "day": "tomorrow", "to_day": "Oct 19"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertEqual(self.db.get_event_decisions().get(FIRST), MOVED)
        self.assertEqual(self.workshop(self.built(0)), [])


class TestInATurn(MoveCase):
    def test_asked_once_it_moves_and_the_reply_stands(self):
        said = "The glaze workshop is on Friday now, same time."
        self.engine.responses = [reply('CALL update_event {"event": "Glaze workshop", "to_day": "tomorrow"}'),
                                 reply(said)]
        out = self.manager.send_user_message("could the glaze workshop happen on friday instead")
        self.assertEqual(out, said)
        self.assertEqual(self.workshop(self.manager.day_plan), [])
        self.assertEqual(len(self.workshop(self.built(1))), 1)


if __name__ == "__main__":
    import unittest
    unittest.main()
