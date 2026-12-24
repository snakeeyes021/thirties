"""When work really started and ended is a record of its own: the plan keeps the hours the user set for work, and the
time left free follows what happened. An invented week: 10:30 AM to 6:30 PM, with short Fridays."""

import unittest
from datetime import timedelta

from tests.fixtures import DAY, at, line_with, make_scheduler
from thirties_core.assistant_tools import Services
from thirties_core.astronomy import set_debug_time
from thirties_core.day_actions import WORK_END, WORK_START, work_line, work_step
from thirties_core.day_times import day_time_facts, due_question, work_span
from thirties_core.messages import status_line, whole_day_lines
from thirties_core.models import EventSpan, SpanCategory
from thirties_core.plan_tools import NOT_DONE, PlanTools
from thirties_core.schedule_format import schedule_sections
from thirties_core.timeline_layout import day_layout


class Case(unittest.TestCase):
    HOURS = (21, 36)  # the first and last work thirty: 10:30 AM to 6:30 PM

    def setUp(self):
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        gen = self.sched.config.general
        gen.work_start_thirty, gen.work_end_thirty = self.HOURS
        gen.week = {"fri": {"work_start_thirty": 18, "work_end_thirty": 27}}  # 9:00 AM to 2:00 PM
        self.now("11:45")
        self.t = self.tools()

    @staticmethod
    def now(hhmm, offset=0):
        set_debug_time(at(hhmm, offset))

    def tools(self, day=DAY):
        plan, pending = self.sched.build_day_plan(day)
        return PlanTools(plan, pending, self.sched, services=Services.for_db(self.sched.state_db))

    def log(self, **times):
        out = self.t.execute("log_day_times", times)
        self.assertFalse(out.startswith(NOT_DONE), out)
        return out

    def work(self, day=DAY):
        return work_span(self.sched.build_day_plan(day)[0])

    def assertPlanned(self, start="10:30", end="18:30", day=DAY, offset=0):
        work = self.work(day)
        self.assertEqual((work.start_dt, work.end_dt), (at(start, offset), at(end, offset)))


class ThePlanKeepsTheUsersHours(Case):

    def test_a_late_start_and_a_late_finish(self):
        self.log(work_started="11:20 AM")
        self.assertPlanned()
        self.assertEqual((self.work().actual_start, self.work().actual_end), (at("11:20"), None))
        self.now("19:10")
        self.log(work_ended="7:05 PM")
        self.assertPlanned()
        self.assertEqual((self.work().actual_start, self.work().actual_end), (at("11:20"), at("19:05")))

    def test_an_early_start_and_an_early_finish(self):
        self.log(work_started="9:50 AM")
        self.now("16:40")
        self.log(work_ended="4:35 PM")
        self.assertPlanned()
        self.assertEqual((self.work().actual_start, self.work().actual_end), (at("09:50"), at("16:35")))

    def test_a_weekday_with_its_own_hours(self):
        friday = DAY + timedelta(days=1)
        self.now("09:50", 1)
        self.t = self.tools(friday)
        self.log(work_started="9:40 AM")
        self.assertPlanned("09:00", "14:00", friday, 1)

    def test_with_a_replan_asked_for_too(self):
        self.now("19:40")
        self.log(work_ended="7:30 PM", replan=True)
        self.assertPlanned()

    def test_a_plan_the_user_changed_is_the_plan(self):
        self.t.execute("update_event", {"event": "Work", "start": "12:00 PM", "end": "5:00 PM"})
        self.now("12:50")
        self.log(work_started="12:40 PM")
        self.assertPlanned("12:00", "17:00")
        self.t.execute("update_event", {"event": "Work", "end": "6:00 PM"})  # and changed again, once at it
        self.assertPlanned("12:00", "18:00")
        self.assertEqual(self.work().actual_start, at("12:40"))
        _, text = due_question(self.sched.build_day_plan(DAY)[0], at("18:00"), {})
        self.assertIn("planned until 6:00 PM", text)  # the plan as it is now, not as it was at the start

    def test_the_assistants_verb_and_its_undo(self):
        from thirties_core.verbs import run
        from thirties_core.verbs.envelope import VerbContext
        ctx = VerbContext(scheduler=self.sched)
        out = run("record_day", {"work_started": "11:20"}, ctx)
        self.assertTrue(out["ok"], out)
        self.assertPlanned()
        self.assertEqual(self.work().actual_start, at("11:20"))
        row = next(i for i in run("look", {}, ctx)["data"]["items"] if i["title"] == "Work")
        self.assertEqual((row["start"], row["end"], row["started_at"]), ("10:30", "18:30", "11:20"))
        run("undo", {"id": out["undo_id"]}, ctx)
        self.assertPlanned()
        self.assertIsNone(self.work().actual_start)

    def test_a_time_that_cant_be_changes_nothing(self):
        self.log(work_started="11:20 AM")
        self.assertTrue(self.t.execute("log_day_times", {"work_started": "7:00 PM"}).startswith(NOT_DONE))
        self.assertEqual(self.work().actual_start, at("11:20"))


class WhatHappenedIsStillTold(Case):

    def test_the_buttons_follow_the_record(self):
        self.assertEqual(work_step(self.t.day_plan, at("11:45"))[0], WORK_START)
        self.log(work_started="11:20 AM")
        step, work = work_step(self.t.day_plan, at("11:45"))
        self.assertEqual((step, work_line(work)), (WORK_END, "Started 11:20 AM"))
        self.now("17:00")
        self.log(work_ended="4:50 PM")
        self.assertIsNone(work_step(self.t.day_plan, at("17:00")))

    def test_the_timeline_card_stays_put_and_says_when_it_was(self):
        before = day_layout(self.t.day_plan, at("11:45")).work[0]
        self.log(work_started="11:20 AM")
        layout = day_layout(self.t.day_plan, at("11:45"))
        self.assertEqual((layout.work[0].row, layout.work[0].rows), (before.row, before.rows))
        self.assertEqual(layout.work[0].times, "10:30 AM – 6:30 PM (started 11:20 AM)")
        self.assertFalse([f for f in layout.stretches if f.start == at("10:30")])  # no gap drawn over the card

    def test_the_assistant_and_the_days_record_say_both(self):
        self.log(work_started="11:20 AM")
        line_with(self.t.schedule_text(), "10:30 AM – 6:30 PM", "Work", "started 11:20 AM")
        self.now("17:00")
        self.log(work_ended="4:50 PM")
        line_with("\n".join(whole_day_lines(self.t.day_plan)), "10:30 AM – 6:30 PM", "Work", "started 11:20 AM",
                  "finished 4:50 PM")

    def test_the_prompts_row_for_work(self):
        from thirties_core.brains.context import _mark_text
        from thirties_core.verbs.envelope import VerbContext
        from thirties_core.verbs.plan import Facts
        self.log(work_started="11:20 AM")
        self.assertEqual(_mark_text(Facts(VerbContext(scheduler=self.sched)), self.work()), "[work, started 11:20]")

    def test_statistics_compare_the_record_with_the_plan(self):
        spans = [EventSpan(f"w{d}", "Work", at("10:30", d), at("18:30", d), SpanCategory.WORK,
                           actual_start=at("11:00", d), actual_end=at("18:00", d), time_source="reported")
                 for d in range(3)]
        text = "\n".join(day_time_facts(spans))
        line_with(text, "starts", "30 minutes later")
        line_with(text, "7h", "planned 8h")


class FreeTimeFollowsWhatHappened(Case):

    def finish_early(self):
        self.now("16:05")
        self.log(work_started="10:30 AM")
        out = self.log(work_ended="4:00 PM")
        return out

    def test_the_hours_after_an_early_finish_are_free(self):
        counts = self.t.day_plan.availability(at("16:05"))
        self.assertIn("Free from 4:00 PM", self.finish_early())
        after = self.t.day_plan.availability(at("16:05"))
        gained = sum(after[k] - counts[k] for k in ("daylight_open", "dark_open"))
        self.assertEqual(gained, 5)  # 4:00 to 6:30
        self.assertEqual(self.t.open_windows(after=at("16:05"))[0][0], at("16:00"))
        layout = day_layout(self.t.day_plan, at("16:05"))
        self.assertEqual(layout.free[0].start, at("16:00"))
        self.assertEqual(layout.work[0].times, "10:30 AM – 6:30 PM (started 10:30 AM, finished 4:00 PM)")

    def test_work_that_is_over_isnt_what_is_on_now(self):
        self.now("16:40")
        self.assertIn("Work", status_line(self.t.day_plan, at("16:40")))
        self.log(work_ended="4:00 PM")
        self.assertNotIn("Work", status_line(self.t.day_plan, at("16:40")))
        shown = schedule_sections(self.t.day_plan, at("16:40"), {"hide_envelopes_in_now": False})
        self.assertNotIn("Work", [r.title for r in shown["now"] + shown["next"]])

    def test_work_begun_early_is_what_is_on_now(self):
        self.now("09:40")
        self.log(work_started="9:35 AM")
        self.assertIn("Work", status_line(self.t.day_plan, at("09:40")))
        self.assertNotIn(at("09:30"), [a for a, _ in self.t.open_windows(after=at("09:40"))])

    def test_working_late_takes_its_time(self):
        self.now("19:20")
        self.log(work_ended="7:20 PM")
        self.assertEqual(self.t.open_windows(after=at("18:30"))[0][0], at("19:30"))

    def test_on_site_work_window_follows_early_finish(self):
        from thirties_core.on_site import works
        self.finish_early()
        spans = works(self.t.day_plan)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].end_dt, at("16:00"))


if __name__ == "__main__":
    unittest.main()
