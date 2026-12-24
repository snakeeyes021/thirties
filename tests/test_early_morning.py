"""The early morning before sunrise belongs to the day it opens (day_edges.py).

An invented winter week: sunrise at 7:17, so each day's canvas starts at 7:00, and sleep from 10:30 PM to 6:00 AM.
A routine at 6:30 AM is on the day that morning opens: in its Agenda, its Timeline and every summary, never at the
end of the night before.
"""

import unittest
from datetime import date, datetime, time, timedelta

from tests.fixtures import DAY, TZ, at, event, make_scheduler
from tests.test_routines import RoutineCase
from thirties_core.assistant_tools import Services
from thirties_core.astronomy import set_debug_time
from thirties_core.calendar_engine import CalendarEvent
from thirties_core.day_edges import day_at, day_of
from thirties_core.messages import missed_items, status_line, whole_day_lines
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.plan_tools import NOT_DONE, PlanTools
from thirties_core.schedule_format import schedule_sections
from thirties_core.timeline_layout import day_layout, move_call, record_call
from thirties_core.verbs import run
from thirties_core.verbs.envelope import VerbContext

TOMORROW, YESTERDAY = DAY + timedelta(days=1), DAY - timedelta(days=1)


class Case(unittest.TestCase):
    def setUp(self):
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler([event("ferry", "06:30", "06:50", "Ferry crossing")])
        self.sched.config.general.sleep_start_thirty, self.sched.config.general.sleep_end_thirty = 45, 12
        self.db, self.ctx = self.sched.state_db, VerbContext(scheduler=self.sched)
        self.now("08:00")

    @staticmethod
    def now(hhmm, offset=0):
        set_debug_time(at(hhmm, offset))

    def plan(self, day=DAY):
        return self.sched.build_day_plan(day)[0]

    def tools(self, day=DAY):
        plan, pending = self.sched.build_day_plan(day)
        return PlanTools(plan, pending, self.sched, services=Services.for_db(self.db))

    def titles(self, day=DAY):
        return [s.title for s in self.plan(day).spans_in_view()]

    def store(self, title, start, end, offset=0, **kw):
        span = EventSpan(title.lower().replace(" ", "-") + str(offset), title, at(start, offset), at(end, offset),
                         SpanCategory.ACTIVITY, **kw)
        self.db.upsert_span(span)
        return span

    def ok(self, name, args):
        out = run(name, args, self.ctx)
        self.assertTrue(out["ok"], out)
        return out

    def today(self):
        from thirties_core.astronomy import get_current_time
        return day_at(self.db, self.sched.config.general, get_current_time(self.sched.tz))


class WhichMorning(Case):
    """Placing at 6:30 AM on a day lands on that day's own morning, by every path."""

    def test_the_place_verb_today_and_on_a_day_ahead(self):
        for day, offset in (("today", 0), ("tomorrow", 1), ((DAY + timedelta(days=4)).isoformat(), 4)):
            with self.subTest(day=day):
                self.ok("place", {"title": f"Stretch {offset}", "day": day, "when": "at", "start": "06:30", "minutes": 30,
                               "overlap": "leave"})
                span = next(s for s in self.plan(DAY + timedelta(days=offset)).spans if s.title == f"Stretch {offset}")
                self.assertEqual(span.start_dt, at("06:30", offset))
                self.assertNotIn(f"Stretch {offset}", self.titles(DAY + timedelta(days=offset - 1)))

    def test_changing_an_item_to_an_early_time(self):
        self.store("Stretch", "09:00", "09:30")
        self.ok("change", {"item": "p:stretch0", "start": "06:30"})
        self.assertEqual(self.db.get_span("stretch0").start_dt, at("06:30"))
        self.ok("change", {"item": "p:stretch0", "day": "tomorrow"})  # found again, and its own time kept
        self.assertEqual(self.db.get_span("stretch0").start_dt, at("06:30", 1))
        self.assertEqual((self.titles().count("Stretch"), self.titles(TOMORROW).count("Stretch")), (0, 1))

    def test_in_the_evening_it_is_still_this_morning_and_the_result_says_so(self):
        self.now("20:00")
        out = self.ok("place", {"title": "Stretch", "day": "today", "when": "at", "start": "06:30", "minutes": 30,
                               "overlap": "leave"})
        self.assertEqual(next(s for s in self.plan().spans if s.title == "Stretch").start_dt, at("06:30"))
        self.assertTrue(any("already past" in n and "tomorrow" in n for n in out["notes"]), out["notes"])
        self.assertNotIn("Stretch", self.titles(TOMORROW))

    def test_the_other_tool_set_too(self):
        t = self.tools(TOMORROW)
        out = t.execute("add_event", {"title": "Stretch", "start": "6:30 AM", "duration": "30 minutes"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertEqual(next(s for s in self.plan(TOMORROW).spans if s.title == "Stretch").start_dt, at("06:30", 1))

    def test_late_at_night_is_still_the_day_before(self):
        self.ok("place", {"title": "Stargazing", "day": "today", "when": "at", "start": "02:00", "minutes": 60,
                           "overlap": "leave"})
        span = next(s for s in self.plan().spans if s.title == "Stargazing")
        self.assertEqual(span.start_dt, at("02:00", 1))
        self.assertIn("Stargazing", self.titles())
        self.assertNotIn("Stargazing", self.titles(TOMORROW))
        self.assertEqual(self.plan(TOMORROW).begins, at("07:00", 1))

    def test_sleep_still_runs_to_the_next_morning(self):
        sleep = next(s for s in self.plan().spans if s.category == SpanCategory.SLEEP)
        self.ok("change", {"item": f"p:{sleep.id}", "start": "23:00", "end": "06:30"})
        stored = self.db.get_span(sleep.id)
        self.assertEqual((stored.start_dt, stored.end_dt), (at("23:00"), at("06:30", 1)))

    def test_to_bed_after_four(self):
        """Up all night: what comes before that sleep is the night's, what comes after is the morning's."""
        sleep = next(s for s in self.plan(YESTERDAY).spans if s.category == SpanCategory.SLEEP
                     and s.start_dt > at("12:00", -1))
        sleep.start_dt, sleep.end_dt = at("05:00"), at("06:30")
        self.db.upsert_span(sleep)
        self.store("Pack the kiln", "04:15", "04:45")
        self.store("Stretch", "06:30", "07:00")
        self.assertIn("Pack the kiln", self.titles(YESTERDAY))
        self.assertNotIn("Pack the kiln", self.titles())
        self.assertIn("Stretch", self.titles())
        gen = self.sched.config.general
        self.assertEqual([day_of(self.db, gen, self.db.get_span(i)) for i in ("pack-the-kiln0", "stretch0")],
                         [YESTERDAY, DAY])


class TheDayReachesBack(Case):
    def setUp(self):
        super().setUp()
        self.store("Stretch", "06:30", "07:00")

    def test_it_is_on_one_day_only(self):
        self.assertEqual((self.titles(YESTERDAY).count("Stretch"), self.titles().count("Stretch"),
                          self.titles(TOMORROW).count("Stretch")), (0, 1, 0))

    def test_the_day_begins_when_they_woke_and_the_one_before_ends_there(self):
        plan, before = self.plan(), self.plan(YESTERDAY)
        self.assertEqual((plan.day_start, plan.begins, before.ends), (at("07:00"), at("06:00"), at("06:00")))
        self.assertTrue(plan.holds(at("06:10")) and not before.holds(at("06:10")))
        self.assertEqual([b.index for b in plan.thirties[:3]], [-2, -1, 0])
        self.assertFalse(any(b.is_sunlight for b in plan.thirties[:2]))
        sky = {b.start_dt: (b.is_sunlight, b.is_twilight) for b in before.blocks}  # the same sky as the night before
        self.assertEqual([(b.is_sunlight, b.is_twilight) for b in plan.early_blocks],
                         [sky[b.start_dt] for b in plan.early_blocks])

    def test_its_today_as_soon_as_it_has_begun(self):
        self.plan(YESTERDAY)  # its night is on record, as on any day the app was used
        for clock, day in (("02:00", YESTERDAY), ("05:50", YESTERDAY), ("06:00", DAY), ("06:40", DAY), ("08:00", DAY)):
            with self.subTest(clock=clock):
                self.now(clock)
                self.assertEqual(self.today(), day)

    def test_a_plain_day_still_starts_at_sunrise(self):
        plan = self.plan(TOMORROW)
        self.assertEqual((plan.begins, len(plan.thirties)), (at("07:00", 1), 48))
        self.now("06:40", 1)
        self.assertEqual(self.today(), DAY)

    def test_waking_early_is_enough(self):
        self.now("08:00", 1)
        t = self.tools(TOMORROW)
        t.execute("log_day_times", {"woke": "5:40 AM"})
        self.assertEqual(t.day_plan.begins, at("05:30", 1))  # the plan in hand...
        self.assertEqual(self.plan(TOMORROW).begins, at("05:30", 1))  # ...and built again
        self.assertEqual(day_layout(self.plan(TOMORROW), at("08:00", 1)).start, at("05:30", 1))

    def test_taken_off_the_day_starts_at_sunrise_again(self):
        self.ok("take_off", {"items": ["p:stretch0"], "to": "remove"})
        self.assertEqual(self.plan().begins, at("07:00"))

    def test_a_calendar_event_goes_with_the_day_that_has_begun(self):
        self.assertIn("Ferry crossing", self.titles())
        self.assertNotIn("Ferry crossing", self.titles(YESTERDAY))

    def test_free_time_counts_it_once(self):
        now = at("06:05")
        self.assertEqual(self.tools().open_windows(after=now)[0], (at("06:00"), at("06:30")))
        self.assertEqual(self.plan(YESTERDAY).availability(now),
                         {"daylight_open": 0, "daylight_total": 0, "dark_open": 0, "dark_total": 0})

    def test_done_at_an_early_time_is_this_morning(self):
        self.now("07:10")
        self.ok("record", {"item": "p:stretch0", "status": "done", "started_at": "06:35", "ended_at": "06:55"})
        done = self.db.get_span("stretch0")
        self.assertEqual((done.actual_start, done.actual_end), (at("06:35"), at("06:55")))
        self.assertIn("Stretch", self.titles())


class EverySummaryAgrees(Case):
    def setUp(self):
        super().setUp()
        self.store("Stretch", "06:30", "07:00")

    def test_next_then_now_then_not_marked_yet(self):
        plan = self.plan()
        for clock, section in (("06:05", "next"), ("06:35", "now"), ("08:10", "not_marked")):
            with self.subTest(clock=clock):
                sections = schedule_sections(plan, at(clock))
                self.assertEqual([k for k, rows in sections.items() if "Stretch" in [r.title for r in rows]], [section])
        self.assertIn("Stretch", status_line(plan, at("06:35")))
        self.assertEqual([s.title for s in missed_items(plan, at("08:10"))], ["Stretch"])
        self.assertTrue(any(line.startswith("6:30 AM") and "Stretch" in line for line in whole_day_lines(plan)))

    def test_the_assistants_context_and_whats_next(self):
        from thirties_core.whats_next import render
        self.now("06:05")
        self.assertIn("Stretch", render(self.plan(), at("06:05"), mode="rest"))
        look = self.ok("look", {"scope": "after_now"})["data"]
        self.assertEqual(look["day"], DAY.isoformat())
        self.assertIn("Stretch", [i["title"] for i in look["items"]])
        self.now("08:10")
        look = self.ok("look", {"scope": "unmarked"})["data"]
        self.assertEqual([i["title"] for i in look["items"]], ["Stretch"])
        self.assertEqual(self.ok("look", {"scope": "leftovers"})["data"]["leftovers"], [])  # not an earlier day's


class OnTheTimeline(Case):
    def setUp(self):
        super().setUp()
        self.span = self.store("Stretch", "06:30", "07:00")

    def test_the_page_starts_where_the_day_begins_in_the_dark(self):
        layout = day_layout(self.plan(), at("06:35"))
        self.assertEqual(layout.start, at("06:00"))
        card = next(c for c in layout.cards if c.span.title == "Stretch")
        self.assertEqual((card.row, card.rows, card.current), (1, 1, True))
        self.assertFalse(layout.sky[0].daylight)
        self.assertGreater(layout.sky[0].bottom, 2)  # dark past 7:00, to sunrise
        self.assertAlmostEqual(layout.now_row, 1 + 5 / 30)

    def test_the_night_before_stops_where_it_begins(self):
        layout = day_layout(self.plan(YESTERDAY), at("20:00", -1), night_open=True)
        self.assertNotIn("Stretch", [c.span.title for c in layout.cards])
        self.assertEqual(layout.end, at("06:00"))

    def test_put_by_hand_at_the_end_of_the_night_it_is_the_next_morning(self):
        """The night opened on a day whose next morning is empty: 6:30 at its end is tomorrow's, and dropping
        something there says which day, since the clock time alone is this morning's."""
        self.sched.config.general.sleep_end_thirty = 14  # to 7:00, so the night's last rows are asleep
        movie = self.store("Movie", "20:00", "21:00")
        layout = day_layout(self.plan(), at("19:00"), night_open=True)
        card = next(c for c in layout.cards if c.span.id == movie.id)
        row = next(s.row for s in layout.slots if s.start == at("06:30", 1))
        _, args = move_call(layout, card, 0, row + 0.5)
        self.assertEqual(args["start"], f"{TOMORROW.isoformat()}T06:30")
        t = self.tools()
        t.by_hand = True
        t.execute("update_event", args)
        self.assertEqual(self.db.get_span(movie.id).start_dt, at("06:30", 1))
        self.assertEqual((self.titles().count("Movie"), self.titles(TOMORROW).count("Movie")), (0, 1))
        self.assertEqual(record_call("Stretch", at("06:30"), 30, self.plan())[1]["start"], "6:30 AM")

    def test_the_week_has_it_in_its_own_column(self):
        from thirties_core.timeline_layout import week_layout
        week = week_layout([self.plan(YESTERDAY), self.plan()], at("08:00"), DAY)
        self.assertEqual([[b.span.title for b in c.bars].count("Stretch") for c in week.columns], [0, 1])


class RoutinesBeforeSunrise(RoutineCase):
    def setUp(self):
        super().setUp()
        self.sched.config.general.sleep_end_thirty = 12
        self.day = DAY + timedelta(days=3)
        set_debug_time(at("20:00", 2))
        self.ctx = VerbContext(scheduler=self.sched, joplin_engine=self.services.joplin, services=self.services)

    def test_a_routine_placed_at_six_thirty_is_on_that_morning(self):
        note = next(n for n in self.services.joplin.fetch_active_notes() if n["id"] == "n_clean")
        out = run("routine", {"op": "place", "name": note["title"], "day": self.day.isoformat(),
                              "parts": [{"start": "06:30", "steps": ["Vacuum", "Mop"]}]}, self.ctx)
        self.assertTrue(out["ok"], out)
        steps = [s for s in self.sched.build_day_plan(self.day)[0].spans_in_view() if s.title in ("Vacuum", "Mop")]
        self.assertEqual([s.start_dt for s in steps], [at("06:30", 3), at("06:45", 3)])
        tonight = self.sched.build_day_plan(self.day - timedelta(days=1))[0]
        self.assertFalse({"Vacuum", "Mop"} & {s.title for s in tonight.spans})
        # placed again, it moves: found on its own morning, never a second copy
        run("routine", {"op": "place", "name": note["title"], "day": self.day.isoformat(),
                        "parts": [{"start": "06:00", "steps": ["Vacuum", "Mop"]}]}, self.ctx)
        plan = self.sched.build_day_plan(self.day)[0]
        self.assertEqual([s.start_dt for s in plan.spans if s.title == "Vacuum"], [at("06:00", 3)])

    def test_the_mornings_set_up_uses_the_usual_early_time(self):
        plan = self.sched.build_day_plan(self.day)[0]
        now = at("05:00", 3)
        self.assertEqual(self.t.assistant.routines._spot(plan, {"at": "06:30"}, now), (at("06:30", 3), ""))
        self.assertEqual(self.t.assistant.routines._spot(plan, {"at": "05:00"}, now), (at("06:00", 3), ""))  # asleep until 6:00
        self.assertEqual(self.t.assistant.routines._spot(plan, {"at": "wake"}, now), (at("06:00", 3), ""))

    def test_skipped_and_unmarked_ones_stay_on_their_morning(self):
        for status in (SpanStatus.SKIPPED, SpanStatus.UNKNOWN):
            span = EventSpan(f"x{status.value}", "Sweep the porch", at("06:30", 3), at("06:45", 3), SpanCategory.TASK,
                             status=status)
            self.sched.state_db.upsert_span(span)
            self.assertIn(span.id, [s.id for s in self.sched.build_day_plan(self.day)[0].spans_in_view()])


class WhenSunriseMoves(Case):
    """Two days whose canvases start at different clock times: a clock change, or sunrise crossing a half hour."""

    def setUp(self):
        super().setUp()
        self.sched.calendar_engine.events = []

    @staticmethod
    def moment(day, hhmm):
        return datetime.combine(day, time.fromisoformat(hhmm), tzinfo=TZ)

    def days_with(self, title, day):
        return [d for d in (day - timedelta(days=1), day, day + timedelta(days=1)) if title in self.titles(d)]

    def stretch_at(self, day, hhmm):
        self.plan(day - timedelta(days=1))
        now = self.moment(day, "05:30")
        set_debug_time(now)
        self.assertEqual(self.today(), day - timedelta(days=1))  # not up yet
        self.ok("place", {"title": "Morning stretch", "day": "today", "when": "at", "start": hhmm, "minutes": 30,
                          "overlap": "leave"})
        (span,) = [s for s in self.db.get_spans_between(now - timedelta(days=2), now + timedelta(days=2))
                   if s.title == "Morning stretch"]
        return span

    def test_before_waking_on_the_day_the_clocks_go_forward(self):
        day = date(2026, 3, 8)
        self.assertEqual(self.stretch_at(day, "06:30").start_dt.isoformat(), "2026-03-08T06:30:00-04:00")
        self.assertEqual(self.days_with("Morning stretch", day), [day])

    def test_before_waking_on_a_day_sunrise_crosses_the_half_hour(self):
        day = next(d for d in (date(2026, 9, 1) + timedelta(days=i) for i in range(90))
                   if (self.plan(d - timedelta(days=1)).day_start.strftime("%H:%M"),
                       self.plan(d).day_start.strftime("%H:%M")) == ("06:30", "07:00"))
        self.assertEqual(self.stretch_at(day, "06:30").start_dt, self.moment(day, "06:30"))
        self.assertEqual(self.days_with("Morning stretch", day), [day])

    def test_later_this_morning_is_not_called_tomorrow(self):
        t = self.tools()
        self.now("06:05", 1)
        out = t.execute("add_event", {"title": "Stretch", "start": "6:30 AM", "duration": "30 minutes"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertEqual(self.db.get_spans_between(at("06:30", 1), at("06:31", 1))[-1].title, "Stretch")
        self.assertNotIn("tomorrow", out)

    def test_a_calendar_event_where_sunrise_crosses_the_half_hour_is_on_one_day(self):
        gen, day = self.sched.config.general, date(2026, 10, 18)
        gen.latitude, gen.longitude = 42.3601, -71.0589
        self.sched.calendar_engine.events = [CalendarEvent(
            id="ferry", summary="Ferry crossing", start_dt=self.moment(day, "06:30"), end_dt=self.moment(day, "06:50"),
            is_ambiguous=False, response_status="accepted")]
        before, plan = self.plan(day - timedelta(days=1)), self.plan(day)
        self.assertEqual((before.day_end, plan.day_start), (self.moment(day, "06:30"), self.moment(day, "07:00")))
        self.assertEqual(self.days_with("Ferry crossing", day), [day])
        self.assertEqual(before.ends, plan.begins)  # no time between them that's on neither
        set_debug_time(self.moment(day, "06:35"))
        self.assertEqual(self.today(), day)


class WorkBeforeSunrise(Case):
    WINTER = date(2026, 12, 15)

    def setUp(self):
        super().setUp()
        gen = self.sched.config.general
        gen.work_start_thirty, gen.work_end_thirty = 13, 28  # 6:30 AM to 2:30 PM
        self.half_past_six = datetime.combine(self.WINTER, time(6, 30), tzinfo=TZ)

    def works(self, day):
        return [s.id for s in self.plan(day).spans_in_view() if s.category == SpanCategory.WORK]

    def test_it_is_on_its_own_day_only(self):
        self.plan(self.WINTER)
        before, mine = "routine-2026-12-14-work", "routine-2026-12-15-work"
        self.assertEqual((self.works(self.WINTER - timedelta(days=1)), self.works(self.WINTER)), ([before], [mine]))
        plan, night = self.plan(self.WINTER), self.plan(self.WINTER - timedelta(days=1))
        self.assertGreater(plan.day_start, self.half_past_six)
        self.assertLessEqual(plan.begins, self.half_past_six)
        self.assertEqual(night.ends, plan.begins)
        self.assertEqual(day_layout(plan, self.half_past_six).start, plan.begins)
        gen = self.sched.config.general
        self.assertEqual(day_of(self.db, gen, self.db.get_span(mine)), self.WINTER)
        set_debug_time(self.half_past_six + timedelta(minutes=5))
        self.assertEqual(self.today(), self.WINTER)

    def test_skipped_it_opens_no_day_and_is_still_on_one(self):
        self.plan(self.WINTER)
        work = self.db.get_span("routine-2026-12-15-work")
        work.status = SpanStatus.SKIPPED
        self.db.upsert_span(work)
        self.assertNotIn(work.id, self.works(self.WINTER - timedelta(days=1)))
        self.assertIn(work.id, self.works(self.WINTER))
        self.assertEqual(self.plan(self.WINTER).begins, self.plan(self.WINTER).day_start)


if __name__ == "__main__":
    unittest.main()
