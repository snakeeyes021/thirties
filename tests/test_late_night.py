"""Something late at night, after midnight and before 4 AM, belongs to the day it ends: it's still ahead at noon.

The day's plan in these tests runs from 7:00 AM to 7:00 AM the next morning.
"""

from datetime import timedelta

from tests.fixtures import DAY, at, event
from tests.test_routines import RoutineCase
from thirties_core.astronomy import set_debug_time
from thirties_core.messages import missed_items
from thirties_core.not_marked import unmarked_spans
from thirties_core.plan_tools import NOT_DONE
from thirties_core.schedule_format import schedule_sections as sections
from thirties_core.scheduler import DeterministicScheduler
from thirties_core.calendar_engine import MockCalendarEngine
from thirties_core.step_times import step_start

FILM = "Lantern film"
STEP = "Feed the fish"


class LateNightCase(RoutineCase):
    def placed(self):
        (span,) = self.spans(self.t, FILM)
        return span

    def view(self, now):
        plan = self.t.day_plan
        return sections(plan, now)

    def assert_late_tonight(self):
        span = self.placed()
        self.assertEqual(span.start_dt, at("02:00", 1))
        plan = self.t.day_plan
        noon, during, after = at("12:12"), at("02:10", 1), at("04:30", 1)
        self.assertNotIn(FILM, [s.title for s in missed_items(plan, noon)])
        self.assertNotIn(FILM, [r.title for r in self.view(noon)["not_marked"]])
        self.assertIn(FILM, [r.title for r in self.view(noon)["next"]])
        self.assertIn(FILM, [r.title for r in self.view(during)["now"]])
        self.assertIn(FILM, [s.title for s in unmarked_spans(plan.spans, after)])


class TestPlacedAfterMidnight(LateNightCase):
    def test_added_at_noon_for_2_am(self):
        set_debug_time(at("12:12"))
        out = self.t.execute("add_event", {"title": FILM, "start": "2:00 AM", "duration": "90 minutes"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assert_late_tonight()

    def test_setting_up_the_day_keeps_a_2_am_routine_part_at_2_am(self):
        out = self.t.execute("put_routine", {"routine": "Studio opening",
                                             "parts": [{"start": "2:00 AM", "items": [STEP]}]})
        self.assertFalse(out.startswith(NOT_DONE), out)
        set_debug_time(at("08:00", 1))
        t = self.tools_for(DAY + timedelta(days=1))
        t.assistant.routines._place_routines(t.day_plan, at("08:00", 1), {"placed": [], "unplaced": [], "moved": [],
                                                                         "on_today": []})
        (span,) = self.spans(t, STEP)
        self.assertEqual(span.start_dt, at("02:00", 2))
        self.assertNotIn(STEP, [x.title for x in missed_items(t.day_plan, at("12:12", 1))])

    def test_a_usual_time_just_before_sunrise_stays_on_this_morning(self):
        start, _ = self.t.assistant.routines._spot(self.t.day_plan, {"at": "06:30"}, at("06:00"))
        self.assertEqual(start, at("06:30"))

    def test_from_4_am_it_is_this_morning_not_tonight(self):
        start, _ = self.t.assistant.routines._spot(self.t.day_plan, {"at": "04:00"}, at("03:50"))
        self.assertEqual(start, at("04:00"))
        passed, _ = self.t.assistant.routines._spot(self.t.day_plan, {"at": "04:00"}, at("06:00"))
        self.assertIsNone(passed)

    def test_a_typed_2_am_in_an_evening_part_is_late_that_night(self):
        self.assertEqual(step_start("2:00 am " + FILM, at("22:00")), at("02:00", 1))
        self.assertEqual(step_start("02:00 " + FILM, at("22:00")), at("02:00", 1))
        self.assertEqual(step_start("2:00 am " + FILM, at("01:30", 1)), at("02:00", 1))
        self.assertEqual(step_start("6:00 am " + FILM, at("07:00")), at("06:00"))


class TestCalendarAfterMidnight(LateNightCase):
    def test_a_calendar_event_at_2_am_tonight(self):
        film = event("film", "02:00", "03:30", FILM)
        film.start_dt, film.end_dt = at("02:00", 1), at("03:30", 1)
        sched = DeterministicScheduler(config=self.sched.config, state_db=self.sched.state_db,
                                       calendar_engine=MockCalendarEngine([film]))
        plan, _ = sched.build_day_plan(DAY)
        self.assertIn(FILM, [r.title for r in sections(plan, at("12:12"))["next"]])
        self.assertNotIn(FILM, [s.title for s in missed_items(plan, at("12:12"))])

    def test_look_and_context_mark_after_midnight_items_clearly_at_noon(self):
        from thirties_core.verbs import run as run_verb
        from thirties_core.verbs.envelope import VerbContext

        set_debug_time(at("12:12"))
        film = event("film", "02:00", "03:30", FILM)
        film.start_dt, film.end_dt = at("02:00", 1), at("03:30", 1)
        sched = DeterministicScheduler(config=self.sched.config, state_db=self.sched.state_db,
                                       calendar_engine=MockCalendarEngine([film]))
        plan, _ = sched.build_day_plan(DAY)
        ctx = VerbContext(scheduler=sched, origin="assistant", brain="test")
        unmarked = run_verb("look", {"scope": "unmarked"}, ctx)
        self.assertTrue(unmarked["ok"])
        self.assertNotIn(FILM, [i["title"] for i in unmarked["data"]["items"]])
        whole = run_verb("look", {"scope": "plan"}, ctx)
        self.assertTrue(whole["ok"])
        row = next(i for i in whole["data"]["items"] if i["title"] == FILM)
        self.assertTrue(row.get("after_midnight"))
        self.assertEqual(row.get("date"), (DAY + timedelta(days=1)).isoformat())
