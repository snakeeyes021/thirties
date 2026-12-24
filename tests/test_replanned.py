"""Right after a replan of the evening, no separate message suggests what to do with it."""

import re
import unittest
from unittest.mock import MagicMock, patch

from tests.fixtures import DAY, at, make_scheduler
from thirties_core import agent_demo, verbs
from thirties_core.astronomy import set_debug_time
from thirties_core.background import BackgroundService
from thirties_core.inference import MockInferenceEngine
from thirties_core.models import EventSpan, SpanCategory
from thirties_core.replanned import evening_just_replanned, mark, recently
from thirties_core.verbs.envelope import VerbContext


class ReplanCase(unittest.TestCase):

    def setUp(self):
        set_debug_time(at("15:58"))  # Work runs 8:30 to 4:00, so the evening's first stretch starts at 4:00
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        self.sched.config.assistant.message_level = "medium"
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        self.svc = BackgroundService(self.sched.config, None, scheduler=self.sched, joplin_engine=joplin,
                                     inference_engine=MockInferenceEngine(), sync_engine=MagicMock())
        self.svc.today = lambda: DAY
        self.db = self.sched.state_db
        self.db.upsert_span(EventSpan("seed", "Sort seed packets", at("17:00"), at("17:30"), SpanCategory.TASK))

    def heads_ups(self, *times):
        with patch("thirties_core.moments.run_moment", return_value="A few things would fit tonight.") as model:
            for t in times:
                set_debug_time(at(t))
                self.svc.stretches(at(t))
        return model.call_count


class TestEveningHeadsUp(ReplanCase):

    def test_left_out_right_after_a_replan(self):
        mark(self.db, at("15:59"))
        self.assertEqual(self.heads_ups("16:01", "16:03"), 0)

    def test_sent_when_nothing_was_replanned(self):
        self.assertEqual(self.heads_ups("16:01"), 1)

    def test_sent_when_the_replan_was_a_while_ago(self):
        mark(self.db, at("15:00"))
        self.assertEqual(self.heads_ups("16:01"), 1)

    def test_one_that_waited_for_the_replan_to_finish_is_left_out_too(self):
        from thirties_core.background import BELL_WAITING
        self.db.set_sync_meta(BELL_WAITING, at("16:00").isoformat())
        mark(self.db, at("16:11"))
        self.assertEqual(self.heads_ups("16:12"), 0)
        self.assertEqual(self.db.get_sync_meta(BELL_WAITING), "")

    def test_a_replan_in_the_morning_is_not_the_evening(self):
        plan = self.svc.manager().day_plan
        mark(self.db, at("09:00"))
        self.assertTrue(recently(self.db, at("09:05")))
        self.assertFalse(evening_just_replanned(self.db, plan, at("09:05")))

    def test_work_finished_early_makes_it_the_evening(self):
        gen = self.sched.config.general
        gen.work_start_thirty, gen.work_end_thirty = 14, 29  # 7:00 AM to 3:00 PM
        set_debug_time(at("14:00"))
        tools = self.svc.manager().tools
        out = tools.execute("log_day_times", {"work_ended": "2:00 PM", "replan": True})
        self.assertIn("finished work", out)
        mark(self.db, at("14:00"))
        plan = self.sched.build_day_plan(DAY)[0]
        work = next(s for s in plan.spans if s.category == SpanCategory.WORK)
        self.assertEqual((work.end_dt, work.actual_end), (at("15:00"), at("14:00")))  # its hours stay as planned
        self.assertTrue(evening_just_replanned(self.db, plan, at("14:02")))
        self.assertFalse(evening_just_replanned(self.db, plan, at("13:59")))


class TestWhatCountsAsAReplan(ReplanCase):

    def directive(self, **kwargs):
        manager = self.svc.manager()

        def respond(text):
            return "The evening is laid out."
        with patch.object(agent_demo, "for_manager", return_value=False), \
                patch.object(manager.brain, "respond", side_effect=respond):
            ok, _ = manager.run_directive("Lay out the evening.", **kwargs)
        self.assertTrue(ok)

    def test_a_replan_button(self):
        self.directive(replanned=True)
        self.assertTrue(recently(self.db, at("15:59")))

    def test_another_button(self):
        self.directive()
        self.assertFalse(recently(self.db, at("15:59")))

    def test_a_replan_asked_for_in_chat(self):
        ctx = VerbContext(scheduler=self.sched, plan_tools=self.svc.manager().tools)
        report = verbs.run("replan", {"mode": "relayout", "dry_run": True}, ctx)
        self.assertTrue(report["ok"], report)
        self.assertFalse(recently(self.db, at("15:59")))
        report = verbs.run("replan", {"mode": "relayout"}, ctx)
        self.assertTrue(report["ok"], report)
        self.assertTrue(recently(self.db, at("15:59")))

    def test_finishing_work_after_a_replan_offers_nothing_more(self):
        set_debug_time(at("16:05"))
        mark(self.db, at("16:04"))
        out = self.svc.manager().tools.execute("log_day_times", {"work_ended": "4:05 PM"})
        self.assertIn("finished work", out)
        self.assertIsNone(re.search("After work:", out), out)

    def test_finishing_work_with_no_replan_still_says_what_is_left(self):
        set_debug_time(at("16:05"))
        out = self.svc.manager().tools.execute("log_day_times", {"work_ended": "4:05 PM"})
        self.assertIn("After work:", out)


if __name__ == "__main__":
    unittest.main()
