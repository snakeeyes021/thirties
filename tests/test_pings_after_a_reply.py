"""A bell or check-in right after the assistant answered, the morning message's own bell, and "Now" after an end.

Invented items, on the fake clock; DAY is Thu Oct 15. Each test fails on the code that sent
these a second or two after the answer."""

import unittest
from datetime import timedelta

from tests.fixtures import at
from tests.test_checkin_each_item import MapCase
from tests.test_schedule_reach import ServiceCase
from thirties_core import whats_next
from thirties_core.background import REPLIED_KEY


class TestRightAfterAnAnswer(ServiceCase):

    def setUp(self):
        super().setUp()
        self.add("mist", "Mist the ferns", "22:30", "22:50")

    def kinds(self, kind):
        return [b for k, b in self.desktop if k == kind]

    def test_a_bell_a_second_after_an_answer_waits_and_then_rings(self):
        self.sched.state_db.set_sync_meta(REPLIED_KEY, at("22:30").isoformat())
        self.svc.starts(at("22:30") + timedelta(seconds=1))
        self.assertEqual(self.kinds("start"), [])
        self.svc.starts(at("22:33"))
        self.assertEqual(len(self.kinds("start")), 1)

    def test_the_morning_message_stamped_later_than_a_stale_now_still_holds_the_bell_back(self):
        self.sched.state_db.set_sync_meta("morning_sent_at", (at("22:30") + timedelta(seconds=30)).isoformat())
        self.svc.starts(at("22:30"))  # the tick's time was taken before the turn finished
        self.assertEqual(self.kinds("start"), [])

    def test_an_answer_stamp_an_hour_ahead_holds_nothing_back(self):
        self.sched.state_db.set_sync_meta(REPLIED_KEY, (at("22:30") + timedelta(hours=1)).isoformat())
        self.svc.starts(at("22:30"))
        self.assertEqual(len(self.kinds("start")), 1)

    def test_a_morning_stamp_an_hour_ahead_holds_nothing_back(self):
        self.sched.state_db.set_sync_meta("morning_sent_at", (at("22:30") + timedelta(hours=1)).isoformat())
        self.svc.starts(at("22:30"))
        self.assertEqual(len(self.kinds("start")), 1)


class TestACheckInAfterAnAnswer(MapCase):

    def test_it_waits_a_moment_and_then_goes_out(self):
        self.sched.state_db.set_sync_meta(REPLIED_KEY, at("09:40").isoformat())
        self.tick("09:40")  # due now, but the assistant answered this second
        self.assertEqual(self.checkins(), [])
        self.tick("09:43")
        self.assertEqual(len(self.checkins()), 1)


class TestNowAfterAnEnd(ServiceCase):

    def test_an_item_the_user_ended_is_not_now(self):
        span = next(s for s in self.sched.state_db.get_spans_between(at("07:00"), at("07:00", 1)) if s.id == "tx")
        span.actual_end = at("17:18")
        span.end_dt = at("17:18")
        self.sched.state_db.upsert_span(span)
        self.svc._manager = None
        plan = self.svc.manager().day_plan
        text = whats_next.render(plan, at("17:19"))
        self.assertNotIn("Now: Sort the receipts", text)


if __name__ == "__main__":
    unittest.main()
