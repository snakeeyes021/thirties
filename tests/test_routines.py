"""Routines and daily anchors set themselves up each morning; weekly patterns; the assistant proposes the day.

R1 (12+ days, 10-18 to 10-30): routines had to be asked for every day instead of going on by themselves. R2: they
were placed in a way the user never uses. A6: the proposal left out the pressing items.
"""

import unittest
from datetime import date, timedelta
from unittest.mock import MagicMock

from tests.fixtures import mark_up, DAY, FakeJoplinAPI, at, event, line_with, make_scheduler
from thirties_core.assistant_tools import Services, _checkbox_id
from thirties_core.astronomy import set_debug_time
from thirties_core.clock import format_clock
from thirties_core.lists import ListCatalog
from thirties_core.models import EventSpan, SpanCategory, SpanStatus, TaskItem
from thirties_core.plan_tools import NOT_DONE, PlanTools
from thirties_core.routines import Routine, RoutineBook, describe_repeat, is_due, next_due, parse_repeat
from thirties_core.week import day_hours, describe_week, parse_days

TITLES = {"n_today": "Today To-Do", "n_errands": "Errands/Admin", "n_routine": "Studio opening",
          "n_clean": "Deep Clean", "n_pack": "Packing List", "n_dev": "Thirties"}
STEPS = ["Feed the fish", "Make coffee", "Pack lunch", "Water the plants", "Breakfast (w/ juice)", "Make bed", "Shower",
         "Journal"]
FIRST = ["Feed the fish", "Make coffee", "Pack lunch", "Water the plants", "Breakfast (w/ juice)"]
SECOND = ["Make bed", "Shower", "Journal", "Brush teeth"]  # Brush teeth isn't in the note (10-30): planned with it anyway
TOMORROW = DAY + timedelta(days=1)


def item(tid, title, note="n_errands", **kw):
    return TaskItem(id=tid, source_notebook="1. Tasks", title=title, is_checkbox_item=True,
                    parent_note_title=TITLES[note], parent_note_id=note, **kw)


class RoutineCase(unittest.TestCase):

    def setUp(self):
        set_debug_time(at("08:00"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        self.sched.config.joplin.write_back, self.sched.config.joplin.api_token = True, "tok"
        self.routine_body = "".join(f"- [ ] {s}\n" for s in STEPS)
        self.api = FakeJoplinAPI({
            "n_today": {"id": "n_today", "body": ""},
            "n_errands": {"id": "n_errands", "body": "- [ ] Call the bank\n- [ ] Buy stamps\n"},
            "n_routine": {"id": "n_routine", "body": self.routine_body},
            "n_clean": {"id": "n_clean", "body": "- [ ] Vacuum\n- [ ] Mop\n"},
        })
        joplin = MagicMock()
        joplin.api_client = self.api
        joplin.config.resolve_joplin_db_path.return_value = None  # the lists aren't re-read from a real Joplin
        joplin.fetch_active_notes.side_effect = lambda: [
            {"id": nid, "title": TITLES.get(nid) or n.get("title", ""), "source_notebook": "1. Tasks", "body": n["body"]}
            for nid, n in self.api.notes.items()]
        self.catalog = ListCatalog(self.sched.state_db)
        for nid, role in (("n_today", "today"), ("n_errands", "list"), ("n_routine", "routine"),
                          ("n_clean", "routine")):
            self.catalog.set_role(nid, role, TITLES[nid])
        self.services = Services.for_db(self.sched.state_db, self.catalog.apply(
            [item("t_bank", "Call the bank"), item("t_stamps", "Buy stamps")]), joplin)
        self.t = self.tools_for(DAY)

    def tools_for(self, day):
        plan, pending = self.sched.build_day_plan(day)
        return PlanTools(plan, pending, self.sched, services=self.services)

    def body(self, note):
        return self.api.notes[note]["body"]

    def spans(self, tools, title):
        return [s for s in tools.day_plan.spans if s.title == title]

    def place_the_users_way(self, tools=None):
        out = (tools or self.t).execute("put_routine", {"routine": "Studio opening", "parts": [
            {"start": "9:00 AM", "items": FIRST}, {"start": "3:00 PM", "items": SECOND}]})
        self.assertFalse(out.startswith(NOT_DONE), out)
        return out


class TestRepeatSchedules(unittest.TestCase):
    """10-30 (added by the user): every day, every other day, every 12 days, some weekdays, or on request; counted
    from the last time it was done."""

    def test_reading_how_often(self):
        gen = make_scheduler().config.general
        cases = {"daily": {"every": "day"}, "every other day": {"every": "days", "n": 2},
                 "every 12 days": {"every": "days", "n": 12}, "every two weeks": {"every": "days", "n": 14},
                 "weekly": {"every": "days", "n": 7}, "work days": {"every": "work_days"},
                 "days off": {"every": "days_off"}, "on request": {"every": "asked"},
                 "only when I ask": {"every": "asked"},
                 "Mondays and Thursdays": {"every": "weekdays", "days": ["mon", "thu"]},
                 "weekends": {"every": "weekdays", "days": ["sat", "sun"]}}
        for text, want in cases.items():
            self.assertEqual(parse_repeat(text, gen), want, text)
        self.assertEqual(describe_repeat({"every": "days", "n": 12}), "every 12 days")
        self.assertEqual(describe_repeat({"every": "weekdays", "days": ["mon", "thu"]}), "on Mon, Thu")
        with self.assertRaises(ValueError):
            parse_repeat("now and then-ish", gen)

    def test_counted_from_the_last_time_it_was_done(self):
        gen = make_scheduler().config.general
        r = Routine("n", "Deep Clean", {"every": "days", "n": 12})
        self.assertTrue(is_due(r, DAY, gen, None))  # never done: due
        self.assertFalse(is_due(r, DAY, gen, DAY - timedelta(days=5)))
        self.assertTrue(is_due(r, DAY, gen, DAY - timedelta(days=12)))
        self.assertTrue(is_due(r, DAY, gen, DAY - timedelta(days=20)))  # overdue stays due until it's done
        self.assertEqual(next_due(r, DAY, gen, DAY - timedelta(days=2)), DAY + timedelta(days=10))
        other = Routine("n", "Laundry", {"every": "days", "n": 2})
        self.assertFalse(is_due(other, DAY, gen, DAY - timedelta(days=1)))
        self.assertTrue(is_due(other, DAY + timedelta(days=1), gen, DAY - timedelta(days=1)))

    def test_weekdays_work_days_and_on_request(self):
        gen = make_scheduler().config.general  # Mon-Fri; DAY is a Thursday
        self.assertTrue(is_due(Routine("n", "x", {"every": "work_days"}), DAY, gen, None))
        self.assertFalse(is_due(Routine("n", "x", {"every": "days_off"}), DAY, gen, None))
        self.assertTrue(is_due(Routine("n", "x", {"every": "days_off"}), DAY + timedelta(days=2), gen, None))
        self.assertFalse(is_due(Routine("n", "x", {"every": "weekdays", "days": ["mon"]}), DAY, gen, None))
        self.assertFalse(is_due(Routine("n", "Packing List"), DAY, gen, None))  # occasional by its name: on request
        self.assertTrue(is_due(Routine("n", "Studio opening"), DAY, gen, None))  # a routine is daily by default


class TestTheMorningSetUp(RoutineCase):

    def test_the_users_placement_is_learned_and_goes_on_by_itself_the_next_morning(self):
        self.place_the_users_way()
        stored = RoutineBook(self.sched.state_db).get("n_routine")
        self.assertEqual([(p["at"], p["items"]) for p in stored.parts], [("09:00", FIRST), ("15:00", SECOND)])
        self.assertEqual(stored.placement_source, "learned")
        self.assertEqual(self.body("n_routine"), self.routine_body)  # the template is never written to

        set_debug_time(at("07:30", 1))  # the next morning, nothing said yet
        t2 = self.tools_for(TOMORROW)
        out = t2.assistant.routines.set_up_current()
        self.assertIn("Studio opening at 9:00 AM and 3:00 PM", out)
        self.assertEqual(self.spans(t2, "Feed the fish")[0].start_dt, at("09:00", 1))
        self.assertEqual(self.spans(t2, "Make bed")[0].start_dt, at("15:00", 1))
        self.assertEqual(len(self.spans(t2, "Brush teeth")), 1)  # the extra step comes along
        self.assertTrue(all(s.end_dt <= at("15:30", 1) for s in self.spans(t2, "Brush teeth")))
        work = self.spans(t2, "Work")[0]
        self.assertEqual((work.start_dt, work.end_dt), (at("08:30", 1), at("16:00", 1)))  # never moved
        self.assertEqual(self.body("n_today"), "- [ ] Studio opening\n" + "".join(
            f"    - [ ] {s}\n" for s in FIRST + SECOND))  # yesterday's group went, today's is one group
        self.assertEqual(self.body("n_routine"), self.routine_body)
        self.assertEqual(t2.assistant.routines.set_up_current(), "")  # once a day
        self.assertEqual(len(self.spans(t2, "Feed the fish")), 1)

    def test_an_extra_step_the_user_always_places_isnt_asked_about_again(self):
        self.assertIn("Ask the user whether to add it", self.place_the_users_way())
        set_debug_time(at("07:30", 1))
        t2 = self.tools_for(TOMORROW)
        t2.assistant.routines.set_up_current()
        t2.execute("remove_event", {"event": self.spans(t2, "Brush teeth")[0].id})
        out = t2.execute("put_routine", {"routine": "Studio opening", "parts": [
            {"start": "3:00 PM", "items": ["Brush teeth"]}]})
        self.assertNotIn("Ask the user", out)

    def test_before_any_placement_its_read_from_recent_plans(self):
        for k in range(1, 4):  # the last three days, placed by hand: fish at 10, shower things at 3
            for title, start in (("Feed the fish", "10:00"), ("Make coffee", "10:00"), ("Shower", "15:00"),
                                 ("Journal", "15:00")):
                self.sched.state_db.upsert_span(EventSpan(f"{title}{k}", title, at(start, -k),
                                                          at(start, -k) + timedelta(minutes=10), SpanCategory.TASK))
        self.sched.state_db.upsert_span(EventSpan("odd", "Shower", at("21:00", -1), at("21:10", -1),
                                                  SpanCategory.TASK))  # once in the evening: not the pattern
        out = self.t.assistant.routines.set_up_current()
        self.assertIn("Studio opening at 10:00 AM and 3:00 PM", out)
        self.assertEqual(self.spans(self.t, "Shower")[0].start_dt.hour, 15)

    def test_a_part_whose_time_has_passed_goes_in_the_first_free_thirty(self):
        set_debug_time(at("13:00"))
        self.t.execute("set_routine", {"routine": "Studio opening", "parts": [
            {"start": "9:00 AM", "items": FIRST}, {"start": "3:00 PM", "items": SECOND}]})
        out = self.t.assistant.routines.set_up_current()
        self.assertEqual(self.spans(self.t, "Make bed")[0].start_dt, at("15:00"))  # still ahead: its usual time
        # missed: from now, alongside Work (11-03: a routine may overlap Work; 11-05: it went
        # after work, to 3 PM)
        self.assertEqual(self.spans(self.t, "Feed the fish")[0].start_dt, at("13:00"))
        line_with(out, "9:00 AM", "1:00 PM")  # its usual time has passed: where it went instead

    def test_planning_before_sunrise_sets_up_the_coming_day(self):
        self.t.execute("set_routine", {"routine": "Studio opening", "parts": [{"start": "9:00 AM", "items": FIRST}]})
        set_debug_time(at("06:30"))  # dark: the diurnal date is still yesterday
        yesterday = self.tools_for(DAY - timedelta(days=1))
        self.assertEqual(yesterday.today(), DAY - timedelta(days=1))
        out = yesterday.assistant.routines.set_up_current()
        self.assertIn("Studio opening at 9:00 AM", out)
        self.assertEqual(self.spans(self.tools_for(DAY), "Feed the fish")[0].start_dt, at("09:00"))
        self.assertFalse(self.spans(yesterday, "Feed the fish"))  # yesterday's waking hours are over: not set up

    def test_a_routine_thats_not_due_stays_off(self):
        self.t.execute("set_routine", {"routine": "Studio opening", "parts": [{"start": "9:00 AM", "items": FIRST}]})
        self.t.execute("set_routine", {"routine": "Deep Clean", "repeat": "every 12 days", "last_done": "Oct 10",
                                       "parts": [{"start": "6:00 PM", "items": ["Vacuum", "Mop"]}]})
        out = self.t.assistant.routines.set_up_current()
        self.assertNotIn("Deep Clean", out)
        self.assertFalse(self.spans(self.t, "Vacuum"))
        section = self.t.assistant.routines.prompt_section()
        line_with(section, "Deep Clean", "every 12 days", "Oct 10", "Oct 22")  # the rule, last done, next due

    def test_the_confirmed_placement_stays_until_the_user_changes_it(self):
        self.place_the_users_way()
        shower = self.spans(self.t, "Shower")[0]
        self.t.execute("update_event", {"event": shower.id, "start": "4:30 PM"})
        out = self.t.execute("set_routine", {"routine": "studio", "confirm": True,
                                             "fallback": "after work on work days"})
        self.assertIn("today's placement as the usual one", out)
        r = RoutineBook(self.sched.state_db).get("n_routine")
        self.assertEqual(r.placement_source, "user")
        self.assertIn({"items": ["Shower"], "at": "16:30", "fallback": "after work on work days"}, r.parts)
        t2 = self.tools_for(TOMORROW)  # a one-off placement another day doesn't change it
        t2.execute("put_routine", {"routine": "Studio opening", "start": "7:00 PM"})
        self.assertEqual(RoutineBook(self.sched.state_db).get("n_routine").parts, r.parts)
        section = self.t.assistant.routines.prompt_section()
        end = format_clock(self.spans(self.t, "Work")[0].end_dt)  # its fallback's time today: when Work ends
        self.assertIn("(if the morning has no room: ", section)
        self.assertIn(f", {end} today)", section)

    def test_two_routines_sharing_a_word_are_told_apart_by_name(self):
        out = self.t.execute("put_routine", {"routine": "Deep Clean", "start": "6:00 PM"})
        self.assertTrue(out.startswith("Put Deep Clean on the plan"), out)
        self.api.notes["n_pack"] = {"id": "n_pack", "body": "- [ ] Charger\n"}
        self.catalog.set_role("n_pack", "routine", "Packing List")
        TITLES["n_routine"] = "Studio opening"
        out = self.t.execute("put_routine", {"routine": "Studio opening", "start": "9:00 AM"})
        self.assertTrue(out.startswith("Put Studio opening on the plan"), out)

    def test_set_up_happens_before_the_first_write_to_today(self):
        self.t.execute("set_anchor", {"title": "Lunch", "time": "12:00 PM"})
        self.t.execute("add_event", {"title": "Call the bank", "start": "5:00 PM", "duration": "30 min",
                                     "task_id": "t_bank"})  # the first write to Today: the day sets itself up
        self.assertTrue(self.spans(self.t, "Lunch"))
        self.assertIn("- [ ] Lunch", self.body("n_today"))


class TestNoOpaqueRoutine(RoutineCase):
    def test_a_routine_never_goes_on_as_one_item(self):
        for tool, args in (("add_event", {"title": "Studio opening", "start": "9:00 AM", "duration": "1 hour"}),
                           ("add_event", {"title": "Deep Clean", "start": "6:00 PM", "duration": "1 hour"}),
                           ("add_task", {"title": "Studio opening", "list": "Errands/Admin"})):
            out = self.t.execute(tool, args)
            self.assertTrue(out.startswith(NOT_DONE), out)
            self.assertIn("put_routine", out)
        self.assertFalse(self.spans(self.t, "Studio opening"))
        out = self.t.execute("put_routine", {"routine": "Studio opening", "start": "9:00 AM"})
        self.assertFalse(out.startswith(NOT_DONE), out)  # the way it goes on: as its parts


class TestNaturalParts(RoutineCase):
    """A routine is placed as its parts: about a thirty each, in order, never all crammed into one."""

    def test_the_notes_own_groups_are_its_parts(self):
        from thirties_core.routines import natural_parts
        body = "".join(f"- [ ] {s}\n" for s in FIRST) + "\n" + "".join(f"- [ ] {s}\n" for s in STEPS[5:])
        self.assertEqual(natural_parts({"body": body}), [FIRST, STEPS[5:]])
        headed = "## Kitchen\n" + "".join(f"- [ ] {s}\n" for s in FIRST) + "## Bathroom\n- [ ] Shower\n"
        self.assertEqual(natural_parts({"body": headed}), [FIRST, ["Shower"]])

    def test_without_groups_the_steps_split_evenly_by_length(self):
        from thirties_core.routines import natural_parts
        self.assertEqual(natural_parts({"body": self.routine_body}), [STEPS[:4], STEPS[4:]])  # 40 min: two thirties
        self.assertEqual(natural_parts({"body": "- [ ] Vacuum\n- [ ] Mop\n"}), [["Vacuum", "Mop"]])  # fits one
        long = {"Shower": 20, "Make bed": 10}
        parts = natural_parts({"body": "- [ ] Make bed\n- [ ] Shower\n- [ ] Journal\n"}, long.get)
        self.assertEqual(parts, [["Make bed", "Shower"], ["Journal"]])  # 35 minutes: two

    def test_a_start_alone_places_each_part_in_its_own_thirty(self):
        out = self.t.execute("put_routine", {"routine": "Studio opening", "start": "9:00 AM"})
        self.assertIn("9:00 AM: " + ", ".join(STEPS[:4]), out)
        self.assertIn("9:30 AM: " + ", ".join(STEPS[4:]), out)
        from thirties_core.clock import thirty_of
        self.assertEqual(thirty_of(self.spans(self.t, "Shower")[0].start_dt), at("09:30"))  # in the second thirty


class TestDailyAnchors(RoutineCase):

    def setUp(self):
        super().setUp()
        self.t.execute("set_anchor", {"title": "Lunch", "time": "12:00 PM"})
        self.t.execute("set_anchor", {"title": "Dinner", "time": "6:00 PM", "duration": "1 hour"})
        self.t.execute("set_anchor", {"title": "Fish food", "time": "5:00 PM", "fixed": True})

    def test_they_go_on_every_morning_and_a_fixed_one_keeps_its_time(self):
        out = self.t.assistant.routines.set_up_current()
        line_with(out, "Lunch", "12:00 PM", "Fish food", "5:00 PM", "Dinner", "6:00 PM")
        self.assertEqual([self.spans(self.t, t)[0].start_dt for t in ("Lunch", "Fish food", "Dinner")],
                         [at("12:00"), at("17:00"), at("18:00")])
        dinner = self.spans(self.t, "Dinner")[0]
        self.assertEqual(dinner.duration_minutes, 60)  # dinner takes an hour (R6)
        fish = self.spans(self.t, "Fish food")[0]
        self.assertTrue(self.t._is_fixed(fish))  # told it can't move (10-27)
        self.assertIn("- [ ] Lunch\n", self.body("n_today"))

    def test_a_fixed_anchor_sits_alongside_whatever_is_there(self):
        sched = make_scheduler([event("vet", "17:00", "17:30", "Vet call")])
        sched.state_db = self.sched.state_db
        self.sched.calendar_engine = sched.calendar_engine
        t = self.tools_for(DAY)
        t.assistant.routines.set_up_current()
        self.assertEqual(self.spans(t, "Fish food")[0].start_dt, at("17:00"))

    def test_passed_anchors_arent_put_on(self):
        set_debug_time(at("13:00"))
        out = self.t.assistant.routines.set_up_current()
        self.assertNotIn("Lunch", out)  # it's moot
        self.assertIn("Dinner at 6:00 PM", out)

    def test_removed_and_on_some_days(self):
        self.t.execute("set_anchor", {"title": "Lunch", "remove": True})
        self.t.execute("set_anchor", {"title": "Dinner", "days": "weekends"})
        out = self.t.assistant.routines.set_up_current()
        self.assertEqual(out, "On today by themselves: Fish food at 5:00 PM.")

    def test_added_after_the_set_up_it_goes_on_today_too(self):
        self.t.assistant.routines.set_up_current()
        out = self.t.execute("set_anchor", {"title": "Walk", "time": "7:00 PM"})
        self.assertIn("It's on today's plan at 7:00 PM", out)

    def test_they_dont_carry_over_and_leave_today_the_next_morning(self):
        self.t.assistant.routines.set_up_current()
        self.api.notes["n_today"]["body"] += "- [ ] Call the bank\n"
        self.assertEqual(self.t.assistant.today_carryover()["keep"], ["Call the bank"])
        lunch = self.spans(self.t, "Lunch")[0]
        self.assertFalse(self.t.assistant._carries_over(lunch))
        set_debug_time(at("07:30", 1))
        t2 = self.tools_for(TOMORROW)
        t2.assistant.routines.set_up_current()
        body = self.body("n_today")
        self.assertEqual(body.count("- [ ] Lunch"), 1)  # yesterday's went, today's is on
        self.assertNotIn("Call the bank", body)  # a leftover waits on its own list (carry.py)

    def test_offered_once(self):
        book = RoutineBook(self.sched.state_db)
        for a in book.anchors():
            a.removed = True
            book.save_anchor(a)
        db = self.sched.state_db
        with db._get_connection() as conn:
            conn.execute("DELETE FROM daily_anchors")
        db.set_sync_meta("anchors_offered", "")
        self.assertIn("OFFER ONCE", self.t.assistant.routines.prompt_section())
        line_with(self.t.assistant.routines.prompt_section(),
                  "Lunch", "12:00 PM", "30m", "Dinner", "6:00 PM", "1h")  # still today
        set_debug_time(at("09:00", 1))
        self.assertNotIn("OFFER ONCE", self.tools_for(TOMORROW).assistant.routines.prompt_section())


class TestSkipping(RoutineCase):

    def setUp(self):
        super().setUp()
        self.t.execute("set_routine", {"routine": "Deep Clean", "repeat": "every 12 days", "last_done": "Oct 3",
                                       "parts": [{"start": "6:00 PM", "items": ["Vacuum", "Mop"]}]})
        self.t.assistant.routines.set_up_current()

    def test_without_saying_how_it_asks_with_the_three_choices(self):
        self.assertTrue(self.spans(self.t, "Vacuum"))
        out = self.t.execute("skip_routine", {"routine": "deep clean"})
        self.assertTrue(out.startswith(NOT_DONE), out)
        line_with(out, "Deep Clean", "Fri Oct 16", "Tue Oct 27")  # the three choices, with their dates
        choices = self.t.assistant.routines.skip_choices("Deep Clean")
        self.assertEqual([(c["how"], c["back"]) for c in choices],
                         [("today", date(2026, 10, 16)), ("this_time", date(2026, 10, 27)), ("until", None)])

    def test_skip_this_time_is_a_full_cycle_later(self):
        out = self.t.execute("skip_routine", {"routine": "Deep Clean", "how": "this time"})
        self.assertEqual(out, "Skipped Deep Clean (2 planned steps off today's plan). Next: Tue Oct 27.")
        self.assertEqual({s.status for s in self.spans(self.t, "Vacuum")}, {SpanStatus.SKIPPED})
        self.assertNotIn("Deep Clean", self.body("n_today"))
        self.assertIsNone(self.sched.state_db.get_task_history(_checkbox_id("n_clean", "Vacuum")))  # not "put off"

    def test_skip_today_and_until(self):
        self.assertIn("Next: Fri Oct 16", self.t.execute("skip_routine", {"routine": "Deep Clean", "how": "today"}))
        out = self.t.execute("skip_routine", {"routine": "Deep Clean", "how": "until", "until": "Monday"})
        self.assertIn("Next: Mon Oct 19", out)

    def test_the_day_page_lists_what_can_still_be_skipped(self):
        r = self.t.assistant.routines
        got = {d["title"]: d for d in r.day_routines()}
        self.assertEqual(got["Deep Clean"]["state"], "On the plan")  # its time goes in the time column (11-05)
        self.assertEqual(got["Deep Clean"]["at"], at("18:00"))
        self.assertEqual([(c["how"], c["back"]) for c in got["Deep Clean"]["choices"]],
                         [("today", date(2026, 10, 16)), ("this_time", date(2026, 10, 27)), ("until", None)])
        self.t.execute("skip_routine", {"routine": "Deep Clean", "how": "this time"})  # what the Skip button calls
        self.assertNotIn("Deep Clean", {d["title"] for d in r.day_routines()})  # skipped: nothing left to skip
        tomorrow = self.tools_for(TOMORROW)
        self.assertNotIn("Deep Clean", {d["title"] for d in tomorrow.assistant.routines.day_routines()})  # not due

    def test_done_counts_from_when_it_was_really_done(self):
        vacuum = self.spans(self.t, "Vacuum")[0]
        self.t.execute("log_outcome", {"event": vacuum.id, "status": "done"})
        self.assertIn("next due Tue Oct 27", self.t.assistant.routines.prompt_section())


class TestWeeklyPatterns(RoutineCase):

    def test_hours_by_weekday(self):
        gen = self.sched.config.general
        gen.week = {"sat": {"sleep_end_thirty": 18}, "fri": {"sleep_start_thirty": 0}}
        self.assertEqual(day_hours(gen, date(2026, 10, 17)).sleep_end, 18)  # a Saturday
        spans = {s.title: s for s in self.sched.routine_spans(date(2026, 10, 16))}  # Friday night
        self.assertEqual(spans["Sleep"].start_dt, at("00:00", 2))
        self.assertEqual(spans["Sleep"].end_dt, at("09:00", 2))  # Saturday's sleep-in
        self.assertEqual(parse_days("Mon-Thu"), ["mon", "tue", "wed", "thu"])
        self.assertEqual(parse_days("Monday and Thursday"), ["mon", "thu"])
        line_with(describe_week(gen), "Mon, Tue, Wed, Thu", "work", "8:30 AM", "4:00 PM")

    def test_the_user_says_their_week_and_work_follows_from_today(self):
        self.t.user_message = "I work 7 to 3 on weekdays, off weekends"
        out = self.t.execute("set_week", {"days": "weekdays", "work_start": "7:00 AM", "work_end": "3:00 PM"})
        self.assertIn("weekdays: work 7:00 AM – 3:00 PM", out)
        self.t.execute("set_week", {"days": "weekends", "no_work": True})
        gen = self.sched.config.general
        self.assertEqual((gen.work_start_thirty, gen.work_end_thirty), (14, 29))  # the usual hours (Preferences)
        work = self.spans(self.t, "Work")[0]
        self.assertEqual((work.start_dt, work.end_dt), (at("07:00"), at("15:00")))  # today's untouched Work
        from thirties_core.settings import Settings
        self.assertEqual(Settings(self.sched.state_db).get("general.work_start_thirty"), 14)  # synced setting

    def test_some_days_differ_and_a_hand_moved_work_stays(self):
        self.t.execute("update_event", {"event": "Work", "end": "5:00 PM"})
        self.t.user_message = "on Thursdays and Fridays I work 10 to 6"
        self.t.execute("set_week", {"days": "Thu, Fri", "work_start": "10:00 AM", "work_end": "6:00 PM"})
        gen = self.sched.config.general
        self.assertEqual(gen.week, {"thu": {"work_start_thirty": 20, "work_end_thirty": 35},
                                    "fri": {"work_start_thirty": 20, "work_end_thirty": 35}})
        self.assertEqual(self.spans(self.t, "Work")[0].end_dt, at("17:00"))  # moved by hand: kept
        friday = {s.title: s for s in self.sched.routine_spans(TOMORROW)}
        self.assertEqual(friday["Work"].start_dt, at("10:00", 1))

    def test_preferences_keep_only_what_differs(self):
        from thirties_core.week import describe_day, with_day_hour
        gen = self.sched.config.general
        gen.week = with_day_hour(gen, "sat", "sleep_end_thirty", 18)  # up at 9 on Saturdays
        self.assertEqual(gen.week, {"sat": {"sleep_end_thirty": 18}})
        self.assertEqual(describe_day(gen, "sat"), "No work · bed 11:00 PM · up 9:00 AM")
        self.assertEqual(describe_day(gen, "mon"), "Usual hours")
        gen.week = with_day_hour(gen, "sat", "sleep_end_thirty", gen.sleep_end_thirty)  # back to the usual
        self.assertEqual(gen.week, {})
        with self.assertRaises(ValueError):
            with_day_hour(gen, "sat", "lunch_thirty", 24)

    def test_only_when_the_user_talks_about_it(self):
        self.t.user_message = "add lunch at noon"
        out = self.t.execute("set_week", {"days": "weekdays", "work_start": "7:00 AM", "work_end": "3:00 PM"})
        self.assertTrue(out.startswith(NOT_DONE), out)


class TestPlacedOnWaking(RoutineCase):
    """10-30: the studio opening's parts belong right after waking; a late riser does the first chunk on
    waking and the second right after (or after work: their call)."""

    def test_parts_follow_waking(self):
        out = self.t.execute("set_routine", {"routine": "Studio opening", "confirm": True, "parts": [
            {"start": "on waking", "items": ["Feed the fish", "Make coffee"]},
            {"start": "right after that", "items": ["Shower", "Journal"]}]})
        self.assertIn("on waking: Feed the fish, Make coffee", out)
        line_with(out, "after", "Shower, Journal")
        book = self.t.assistant.routines.book()
        note = self.t.assistant._routines()[0]
        self.assertEqual([p["at"] for p in book.get(note["id"], note["title"]).parts], ["wake", "wake+1"])
        from thirties_core.clock import thirty_ceil
        from thirties_core.day_times import wake_time
        plan = self.t.day_plan
        history = self.sched.state_db.get_spans_between(plan.day_start - timedelta(hours=18), plan.day_start)
        sleep_end = wake_time(plan, history) or plan.day_start  # this morning's waking (the night before's Sleep)
        set_debug_time(sleep_end - timedelta(minutes=5))
        self.sched.state_db.set_sync_meta(f"routines_set_up:{plan.target_date.isoformat()}", "")
        self.t.assistant.routines.set_up_day(plan)
        start = {s.title: s.start_dt for s in self.t.day_plan.spans}
        self.assertEqual(start["Feed the fish"], thirty_ceil(sleep_end))
        self.assertEqual(start["Shower"], thirty_ceil(sleep_end) + timedelta(minutes=30))


class TestSetUpWhenTheUserIsUp(RoutineCase):
    """11-05: the routine was laid out for a 6:30 wake, and its first part pushed to after work; the user woke at
    9. The day is set up with the user's first message, and a part "on waking" goes in the thirty they're in."""

    def test_a_late_first_message_puts_the_waking_part_now_and_the_next_right_after(self):
        self.t.execute("set_routine", {"routine": "Studio opening", "confirm": True, "parts": [
            {"start": "on waking", "items": FIRST}, {"start": "right after that", "items": SECOND}]})
        set_debug_time(at("09:45"))  # in the middle of Work (8:30 to 4)
        self.t.assistant.routines.set_up_current()
        # 15 minutes left of the 9:30 block: the part doesn't fit, so the next block (11-06)
        self.assertEqual(self.spans(self.t, "Feed the fish")[0].start_dt, at("10:00"))
        self.assertEqual(self.spans(self.t, "Make bed")[0].start_dt, at("10:30"))
        work = self.spans(self.t, "Work")[0]
        self.assertEqual((work.start_dt, work.end_dt), (at("08:30"), at("16:00")))  # alongside, never moved


    def test_parts_whose_clock_times_passed_follow_each_other_from_now(self):
        # a stored placement of 6:30 and 7:00, and the user's first message at 9:45 (11-05)
        self.t.execute("set_routine", {"routine": "Studio opening", "confirm": True, "parts": [
            {"start": "6:30 AM", "items": FIRST}, {"start": "7:00 AM", "items": SECOND}]})
        set_debug_time(at("09:45"))
        self.t.assistant.routines.set_up_current()
        self.assertEqual(self.spans(self.t, "Feed the fish")[0].start_dt, at("10:00"))
        self.assertEqual(self.spans(self.t, "Make bed")[0].start_dt, at("10:30"))

class TestTheFallbackWhenTheDayIsCrunched(RoutineCase):
    """The studio opening happens when the user actually wakes, even during Work; the shower group goes in the
    next block, right after it. Its fallback (a clock time, or after work) is for a day that really has no room:
    the model's call or the user's, shown to the model with today's time for it; the set-up never sends a part
    there by itself (a later part had gone to its fallback, though the user does it next)."""

    def set_up(self, fallback, up="09:45"):
        self.t.execute("set_routine", {"routine": "Studio opening", "confirm": True, "parts": [
            {"start": "on waking", "items": FIRST}, {"start": "right after that", "items": SECOND}]})
        if fallback:
            self.t.execute("set_routine", {"routine": "Studio opening", "fallback": ["", fallback]})
        set_debug_time(at(up))
        summary = self.t.assistant.routines.set_up_current()
        return (self.spans(self.t, "Feed the fish")[0].start_dt, self.spans(self.t, "Make bed")[0].start_dt, summary)

    def test_up_during_work_the_second_part_still_follows_the_first(self):
        fish, bed, summary = self.set_up("7:20 PM when the day is crunched")
        self.assertEqual(fish, at("10:00"))  # on waking, regardless of Work
        self.assertEqual(bed, at("10:30"))  # right after it, not at the fallback
        self.assertNotIn("7:20 PM", summary)
        work = self.spans(self.t, "Work")[0]
        self.assertEqual((work.start_dt, work.end_dt), (at("08:30"), at("16:00")))

    def test_an_after_work_fallback_isnt_used_by_itself(self):
        self.assertEqual(self.set_up("after work")[1], at("10:30"))
        end = format_clock(self.spans(self.t, "Work")[0].end_dt)
        self.assertIn(f"after work, {end} today", self.t.assistant.routines.prompt_section())

    def test_on_a_free_morning_the_next_block(self):
        self.t.execute("remove_event", {"event": "Work"})  # a day off: nothing crunched
        fish, bed, _ = self.set_up("3 PM when the day is crunched")
        self.assertEqual((fish, bed), (at("10:00"), at("10:30")))

    def test_with_no_fallback_the_next_block(self):
        self.assertEqual(self.set_up("")[1], at("10:30"))

    def test_a_fallback_already_past_keeps_the_next_block(self):
        self.assertEqual(self.set_up("at 9 AM if it's busy")[1], at("10:30"))

    def test_the_fallback_is_read_from_the_users_words(self):
        from thirties_core.routines import fallback_start
        plan = self.t.day_plan
        self.assertEqual(fallback_start("3 PM when the day is crunched", plan), at("15:00"))
        self.assertEqual(fallback_start("around 2:30pm", plan), at("14:30"))
        self.assertEqual(fallback_start("straight after work", plan), at("16:00"))
        self.assertIsNone(fallback_start("whenever there's room", plan))


class TestTheFirstBlockMustFit(RoutineCase):
    """11-06: up at 9:25, the studio opening went in the 9:00 block with 5 minutes left. The current block only
    if the part fits in what's left of it (at most 5 minutes short); else the next one."""

    def place_at(self, hhmm):
        self.t.execute("set_routine", {"routine": "Studio opening", "confirm": True, "parts": [
            {"start": "6:30 AM", "items": FIRST}, {"start": "7:00 AM", "items": SECOND}]})
        set_debug_time(at(hhmm))
        self.t.assistant.routines.set_up_current()
        return (self.spans(self.t, "Feed the fish")[0].start_dt, self.spans(self.t, "Make bed")[0].start_dt)

    def test_up_at_9_25_this_morning(self):
        self.assertEqual(self.place_at("09:25"), (at("09:30"), at("10:00")))

    def test_up_at_9_02_it_still_fits(self):
        self.assertEqual(self.place_at("09:02"), (at("09:00"), at("09:30")))

    def test_up_at_9_28(self):
        self.assertEqual(self.place_at("09:28"), (at("09:30"), at("10:00")))

    def test_up_at_9_58(self):
        self.assertEqual(self.place_at("09:58"), (at("10:00"), at("10:30")))

class TestProposingTheDay(RoutineCase):

    def setUp(self):
        super().setUp()
        self.catalog.set_urgency("t_bank", "now")
        self.catalog.set_urgency("t_stamps", "soon", DAY + timedelta(days=2))
        self.services.tasks += [item("t_garage", "Clean the garage"), item("t_maybe", "Learn the banjo"),
                                item("t_done", "Return the library books")]
        self.catalog.set_urgency("t_garage", "soon")
        self.catalog.set_urgency("t_maybe", "someday")
        self.catalog.set_urgency("t_done", "now")
        self.sched.state_db.record_task_completed("t_done", DAY - timedelta(days=1))
        for _ in range(4):
            self.sched.state_db.record_task_deferred("t_garage")
        self.services.tasks = self.catalog.apply(self.services.tasks)
        self.sched.attach_history_to_tasks(self.services.tasks)

    def test_candidates_are_whats_pressing_not_the_backlog(self):
        cands = self.t.assistant.proposals.candidates()
        self.assertEqual([c["title"] for c in cands], ["Buy stamps", "Call the bank", "Clean the garage"])
        self.assertNotIn("30-minute start", cands[2]["why"])  # put off often: no smaller re-offer (backoff.py)
        text = self.t.execute("day_options", {})
        line_with(text, "Buy stamps", "due Saturday", "Errands/Admin", "no usual length on record",
                  "task_id=t_stamps")  # horizons
        self.assertIn("Free time:\n- 4:30 PM – ", text)  # after work (and half an hour clear after it), before bed

    def test_the_proposal_is_the_plan_at_once(self):
        # 11-06: a proposed schedule is the schedule; it needs no approval
        section = self.t.assistant.proposals.prompt_section()
        self.assertTrue(section.startswith("DAY OPTIONS"), section)
        out = self.t.execute("propose_day", {"items": [{"item": "t_stamps", "start": "4:30 PM"},
                                                       {"item": "Call the bank", "start": "5:30 PM"}],
                                             "why": "the stamps are due Saturday"})
        line_with(out, "4:30 PM", "Buy stamps")
        line_with(out, "5:30 PM", "Call the bank")
        self.assertEqual([self.spans(self.t, t)[0].start_dt for t in ("Buy stamps", "Call the bank")],
                         [at("16:30"), at("17:30")])
        self.assertIn("not a question", out)
        self.assertEqual(self.spans(self.t, "Buy stamps")[0].task_id, "t_stamps")
        self.assertIn("- [ ] Buy stamps", self.body("n_today"))
        self.assertFalse(self.t.assistant.proposals.pending())
        self.assertEqual(self.t.assistant.proposals.prompt_section(), "")  # proposed once
        self.assertIn("already on the plan", self.t.execute("apply_day_proposal", {}))

    def test_only_into_the_free_time(self):
        out = self.t.execute("propose_day", {"items": [{"item": "Call the bank", "start": "10:00 AM"}]})
        self.assertTrue(out.startswith(NOT_DONE), out)
        line_with(out, "Call the bank", "10:00 AM", "free time")
        self.assertFalse(self.spans(self.t, "Call the bank"))
        out = self.t.execute("propose_day", {"items": [{"item": "Call the bank", "start": "4:30 PM"},
                                                       {"item": "Buy stamps", "start": "4:30 PM"}]})
        self.assertIn("overlaps another proposed item", out)

    def test_pythons_own_proposal_when_no_model_picks(self):
        items = self.t.assistant.proposals.default_items()
        self.assertEqual([(i["title"], i["start"][11:16]) for i in items],
                         [("Buy stamps", "16:30"), ("Call the bank", "17:30"), ("Clean the garage", "18:30")])
        # not the moment work ends at 4:00: half an hour stays clear after it (breathing room)

    def test_routines_and_anchors_arent_candidates(self):
        self.services.tasks += [item(_checkbox_id("n_routine", "Shower"), "Shower", "n_routine")]
        self.services.tasks = self.catalog.apply(self.services.tasks)
        self.t.execute("set_anchor", {"title": "Call the bank", "time": "5:00 PM"})
        self.assertNotIn("Shower", [c["title"] for c in self.t.assistant.proposals.candidates()])
        self.assertNotIn("Call the bank", [c["title"] for c in self.t.assistant.proposals.candidates()])


class TestTheMorningMessage(RoutineCase):

    def setUp(self):
        super().setUp()
        from thirties_core.background import BackgroundService
        from thirties_core.conversation import ConversationManager
        from thirties_core.inference import MockInferenceEngine
        self.catalog.set_urgency("t_bank", "now")
        self.services.tasks = self.catalog.apply(self.services.tasks)
        self.engine = MockInferenceEngine()
        plan, pending = self.sched.build_day_plan(DAY)
        self.m = ConversationManager(plan, self.services.tasks, pending, self.sched,
                                     joplin_engine=self.services.joplin, inference_engine=self.engine)
        self.sent = []
        self.svc = BackgroundService(self.sched.config, lambda t, b, k: self.sent.append((k, b)), scheduler=self.sched,
                                     joplin_engine=self.services.joplin, inference_engine=self.engine,
                                     sync_engine=MagicMock())
        self.svc.today = lambda: DAY
        self.svc._manager, self.svc._day = self.m, DAY
        self.m.tools.execute("set_anchor", {"title": "Lunch", "time": "12:00 PM"})
        self.m.tools.execute("set_routine", {"routine": "Studio opening", "parts": [
            {"start": "9:00 AM", "items": FIRST}, {"start": "3:00 PM", "items": SECOND}]})

    def test_at_wake_the_day_is_set_up_then_proposed(self):
        self.engine.responses = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"name": "propose_day", "arguments": {"items": [{"item": "t_bank", "start": "4:00 PM"}]}}]},
            {"role": "assistant", "content": "For after work:\n- 4:00 PM – Call the bank\nIt's the pressing one."},
            {"role": "assistant", "content": "For after work, the bank call: it's the pressing one."}]
        mark_up(self.sched.state_db, at("07:45"))  # the first message of the day
        self.svc.rollover(at("08:00"))
        self.assertEqual([k for k, _ in self.sent], ["rollover"])  # one message (10-31: three at sunrise)
        # the wrong time is sent back once; the day's list under the reply is Python's (morning_day.place_day_list)
        self.assertIn("it's the pressing one.", self.sent[0][1])
        self.assertIn("\n4:30 PM Call the bank", self.sent[0][1])
        self.assertNotRegex(self.sent[0][1], r"4:00( PM)? – Call the bank")
        self.assertTrue(any(s.title == "Lunch" for s in self.m.day_plan.spans))  # set up, and not listed
        self.assertNotIn("On today by themselves", self.sent[0][1])
        self.assertTrue(any(s.title == "Call the bank" for s in self.m.day_plan.spans))  # on the plan: no yes needed
        visible = [h["content"] for h in self.m.history()]
        self.assertFalse(any(v.startswith("[Morning") for v in visible))  # the instruction stays hidden
        self.assertTrue(any("Call the bank" in v for v in visible))
        self.svc.rollover(at("08:30"))
        self.assertEqual(len(self.sent), 1)  # once a day

    def test_without_a_model_python_proposes(self):
        self.m.brain_name = "slm"
        mark_up(self.sched.state_db, at("07:45"))  # the first message of the day
        self.svc.rollover(at("08:00"))
        self.assertEqual(len(self.sent), 1)
        kind, text = self.sent[0]
        self.assertTrue(text.startswith("☀️ Good morning! "), text)
        self.assertRegex(text, r"On the plan for the free time:\n4:30( PM)? Call the bank$")  # a notice, after
        # the half hour kept clear after work
        self.assertTrue(any(s.title == "Call the bank" for s in self.m.day_plan.spans))

    def test_a_model_reply_without_a_proposal_isnt_shown_beside_pythons(self):
        # 10-31 sim: the model wrote a plan but never called propose_day; Python's went out, and the app showed both
        self.engine.responses = [{"role": "assistant", "content": "☀️ Good morning! How about the bank at 4?"}]
        mark_up(self.sched.state_db, at("07:45"))  # the first message of the day
        self.svc.rollover(at("08:00"))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("\n4:30 PM Call the bank", self.sent[0][1])  # half an hour clear after work
        self.assertIn("\n3:00 PM Make bed, Shower, Journal", self.sent[0][1])  # routines are listed, by part
        self.assertIn("\n12:00 PM Lunch", self.sent[0][1])  # and the meals
        self.assertNotIn("\n- ", self.sent[0][1])  # plain lines
        visible = [h["content"] for h in self.m.history()]
        self.assertFalse(any("the bank at 4" in v for v in visible))

    def test_the_first_message_of_the_day_sets_it_up_before_the_model_looks(self):
        self.engine.responses = [{"role": "assistant", "content": "Morning!"}]
        self.m.send_user_message("good morning")
        prompt = self.engine.call_history[0][0]["content"]
        line_with(prompt, "Studio opening", "9:00 AM", "3:00 PM", "Lunch", "12:00 PM")
        self.assertIn("DAY OPTIONS", prompt)
        self.assertIn("ROUTINES AND DAILY ANCHORS", prompt)


class TestSync(unittest.TestCase):

    def test_routines_and_anchors_sync_last_write_wins(self):
        a, b = make_scheduler().state_db, make_scheduler().state_db
        book_a, book_b = RoutineBook(a), RoutineBook(b)
        book_a.save(Routine("n_routine", "Studio opening", {"every": "days", "n": 2},
                            [{"items": ["Shower"], "at": "15:00", "fallback": ""}], "user"))
        from thirties_core.routines import Anchor
        book_a.save_anchor(Anchor("Lunch", "12:00"))
        for record in book_a.all_records():
            self.assertTrue(book_b.merge_record(record))
        self.assertEqual(book_b.get("n_routine").repeat, {"every": "days", "n": 2})
        self.assertEqual([x.title for x in book_b.anchors()], ["Lunch"])
        for record in book_a.all_records():
            self.assertFalse(book_b.merge_record(record))  # nothing newer
        from thirties_core.sync_engine import SyncEngine
        self.assertIn("routines", SyncEngine(config=make_scheduler().config, state_db=a,
                                             joplin_engine=MagicMock())._stores())


if __name__ == "__main__":
    unittest.main()
