"""The configurable schedule layout: sections, clock style, ranges, routine grouping, and the look scope.

Invented tasks and times only.
"""

from __future__ import annotations

import unittest
from typing import Any, Dict, Optional

from tests.fixtures import DAY, at, make_scheduler
from thirties_core.astronomy import set_debug_time
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.plan_tools import PlanTools
from thirties_core.schedule_format import (
    DEFAULT_SCHEDULE_FORMAT,
    SECTION_TOKENS,
    SETTING_KEY,
    load_schedule_format,
    render_schedule,
    save_schedule_format,
    schedule_data,
    validate_format,
)
from thirties_core.verbs import VerbContext, run as run_verb
from thirties_core.verbs.read import v_look


class FormatCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        self.db = self.sched.state_db

    def add(self, sid: str, title: str, start: str, end: str, *, status=SpanStatus.PLANNED,
            cat=SpanCategory.TASK, source: str = "user") -> None:
        self.db.upsert_span(EventSpan(id=sid, title=title, start_dt=at(start), end_dt=at(end), category=cat,
                                      status=status, source=source))

    def plan(self):
        return self.sched.build_day_plan(DAY)[0]

    def render(self, now: str, fmt: Optional[Dict[str, Any]] = None, **kw: Any) -> str:
        return render_schedule(self.plan(), at(now), fmt, **kw)


class SettingTests(FormatCase):
    def test_defaults(self):
        from thirties_core.settings import SETTINGS
        self.assertEqual(load_schedule_format(self.db), DEFAULT_SCHEDULE_FORMAT)
        self.assertEqual(SETTING_KEY, "schedule.format")
        self.assertEqual(SETTINGS[SETTING_KEY].scope, "shared")
        self.assertEqual([t for t, _ in SECTION_TOKENS], ["now", "next", "not_marked", "if_time", "done"])

    def test_save_and_load_round_trip(self):
        saved = save_schedule_format(self.db, {"sections": ["next", "now"], "clock_12h": False})
        self.assertEqual(saved["sections"], ["next", "now"])
        loaded = load_schedule_format(self.db)
        self.assertEqual(loaded["sections"], ["next", "now"])
        self.assertFalse(loaded["clock_12h"])
        self.assertTrue(loaded["group_routines"])

    def test_unknown_section_is_refused(self):
        with self.assertRaises(ValueError):
            save_schedule_format(self.db, {"sections": ["now", "tomorrow"]})

    def test_non_boolean_is_refused(self):
        with self.assertRaises(ValueError):
            validate_format({"clock_12h": "yes"})

    def test_unknown_option_is_refused(self):
        with self.assertRaises(ValueError):
            validate_format({"colour": "blue"})

    def test_duplicate_sections_collapse(self):
        self.assertEqual(validate_format({"sections": ["now", "now", "next"]})["sections"], ["now", "next"])

    def test_unreadable_stored_value_falls_back(self):
        from thirties_core.settings import Settings

        Settings(self.db).set(SETTING_KEY, {"sections": ["bogus", "next"], "clock_12h": "maybe"})
        loaded = load_schedule_format(self.db)
        self.assertEqual(loaded["sections"], ["next"])
        self.assertTrue(loaded["clock_12h"])


class SectionTests(FormatCase):
    def setUp(self):
        super().setUp()
        self.add("a", "Review the notes", "10:00", "10:30")
        self.add("b", "Call the plumber", "10:30", "11:00")
        self.add("c", "Eat lunch", "12:00", "12:30", cat=SpanCategory.ACTIVITY)

    def test_now_and_next_with_ranges_only_before_a_gap(self):
        text = self.render("10:10")
        self.assertEqual(text, "Now:\n10:00 AM – Review the notes\n\n"
                               "Next:\n10:30–11:00 AM – Call the plumber\n12:00–12:30 PM – Eat lunch")

    def test_back_to_back_rows_show_only_their_start(self):
        self.add("d", "Pay the invoice", "11:00", "11:30")
        text = self.render("10:10")
        self.assertIn("\n10:30 AM – Call the plumber\n11:00–11:30 AM – Pay the invoice\n", text + "\n")

    def test_every_row_a_range_when_the_option_is_off(self):
        text = self.render("10:10", {"ranges_only_before_gap": False})
        self.assertIn("10:00–10:30 AM – Review the notes", text)

    def test_work_and_sleep_are_hidden_in_now_by_default(self):
        text = self.render("10:10")
        self.assertNotIn("Work", text)
        self.assertNotIn("Sleep", text)

    def test_envelopes_show_when_the_option_is_off(self):
        text = self.render("10:10", {"hide_envelopes_in_now": False})
        self.assertIn("Work", text.split("Next:")[0])

    def test_free_now_says_until_when(self):
        self.assertEqual(self.render("11:10", {"sections": ["now"]}), "Now: free until 12:00 PM")

    def test_nothing_left_says_so(self):
        self.assertEqual(self.render("20:10", {"sections": ["next"]}), "Next: nothing else planned today")

    def test_not_marked_lists_past_planned_items_by_title(self):
        text = self.render("11:10")
        self.assertIn("Not Marked Yet:\nReview the notes\nCall the plumber", text)

    def test_not_marked_leaves_out_done_skipped_and_what_is_now(self):
        self.add("e", "Water the ferns", "09:00", "09:30", status=SpanStatus.DONE)
        self.add("f", "Stretch", "09:30", "10:00", status=SpanStatus.SKIPPED)
        text = self.render("10:40")
        marked = text.split("Not Marked Yet:")[1].split("\n\n")[0]
        self.assertNotIn("Water the ferns", marked)
        self.assertNotIn("Stretch", marked)
        self.assertNotIn("Call the plumber", marked)  # it's on now
        self.assertIn("Review the notes", marked)

    def test_empty_optional_sections_are_left_out(self):
        text = self.render("09:10", {"sections": ["now", "next", "not_marked", "if_time", "done"]})
        self.assertNotIn("Not Marked Yet", text)
        self.assertNotIn("If there's time", text)
        self.assertNotIn("Done today", text)

    def test_if_time_items(self):
        text = self.render("09:10", if_time_items=["Sort the shelf", "  ", "Rake leaves"])
        self.assertTrue(text.endswith("If there's time:\nSort the shelf\nRake leaves"))

    def test_if_time_excludes_items_already_on_plan_including_not_marked(self):
        text = self.render("11:10", if_time_items=["Review the notes", "Sort the shelf"])
        self.assertIn("Not Marked Yet:\nReview the notes", text)
        if_time_part = text.split("If there's time:")[1]
        self.assertIn("Sort the shelf", if_time_part)
        self.assertNotIn("Review the notes", if_time_part)
        data = schedule_data(self.plan(), at("11:10"), if_time_items=["Review the notes", "Sort the shelf"])
        self.assertEqual([x["title"] for x in data["items"]["if_time"]], ["Sort the shelf"])

    def test_done_section(self):
        self.add("e", "Water the ferns", "09:00", "09:30", status=SpanStatus.DONE)
        text = self.render("10:10", {"sections": ["done"]})
        self.assertEqual(text, "Done today:\n9:00–9:30 AM – Water the ferns")

    def test_section_order_follows_the_setting(self):
        text = self.render("10:10", {"sections": ["next", "now"]})
        self.assertLess(text.index("Next:"), text.index("Now:"))

    def test_twenty_four_hour_clock(self):
        text = self.render("14:10", {"clock_12h": False, "sections": ["next"]})
        self.assertEqual(text, "Next: nothing else planned today")
        self.add("g", "Evening walk", "16:00", "16:30")
        self.assertEqual(self.render("14:10", {"clock_12h": False, "sections": ["next"]}),
                         "Next:\n16:00–16:30 – Evening walk")

    def test_times_snap_to_half_hour_blocks(self):
        self.add("h", "Sort the pantry", "13:10", "13:40")
        text = self.render("09:10", {"sections": ["next"]})
        self.assertIn("1:00–2:00 PM – Sort the pantry", text)

    def test_calendar_and_exact_time_exceptions_keep_exact_minutes(self):
        self.add("h", "Sort the pantry", "13:10", "13:40")
        self.add("cal", "Dentist", "14:45", "15:20", cat=SpanCategory.CALENDAR, source="calendar")
        self.add("tr", "Evening train", "18:15", "18:45")
        text = self.render("09:10", {"sections": ["next"]}, exact_ids={"tr"})
        self.assertIn("1:00–2:00 PM – Sort the pantry", text)
        self.assertIn("2:45–3:20 PM – Dentist", text)
        self.assertIn("6:15–6:45 PM – Evening train", text)

    def test_exact_times_without_block_snapping(self):
        self.add("h", "Sort the pantry", "13:10", "13:40")
        text = self.render("09:10", {"sections": ["next"], "half_hour_blocks": False})
        self.assertIn("1:10–1:40 PM – Sort the pantry", text)

    def test_range_across_noon_keeps_both_meridiems(self):
        self.add("j", "Long call", "11:30", "12:00")
        text = self.render("09:10", {"sections": ["next"], "ranges_only_before_gap": False})
        self.assertIn("11:30 AM–12:00 PM – Long call", text)

    def test_formatting_never_touches_the_plan(self):
        plan = self.plan()
        before = [(s.id, s.start_dt, s.end_dt, s.status) for s in plan.spans]
        render_schedule(plan, at("10:10"), None, if_time_items=["x"])
        self.assertEqual(before, [(s.id, s.start_dt, s.end_dt, s.status) for s in plan.spans])


class RoutineGroupTests(FormatCase):
    def setUp(self):
        super().setUp()
        self.add("routine-1", "Stretch", "09:00", "09:30", source="routine")
        self.add("routine-2", "Make tea", "09:30", "10:00", source="routine")
        self.add("routine-3", "Journal", "13:00", "13:30", source="routine")
        self.add("k", "Write the report", "10:00", "11:00")

    def test_back_to_back_routine_steps_are_one_line(self):
        text = self.render("08:10", {"sections": ["next"]})
        self.assertIn("9:00 AM – Stretch, Make tea\n10:00–11:00 AM – Write the report", text)
        self.assertIn("Journal", text)

    def test_named_routine_group(self):
        text = self.render("08:10", {"sections": ["next"]},
                           routine_groups={"Morning routine": ["Stretch", "Make tea"]})
        self.assertIn("Morning routine (Stretch, Make tea)", text)

    def test_grouping_can_be_turned_off(self):
        text = self.render("08:10", {"sections": ["next"], "group_routines": False})
        self.assertIn("9:00 AM – Stretch", text)
        self.assertIn("9:30 AM – Make tea", text)

    def test_a_single_step_stays_as_it_is(self):
        text = self.render("08:10", {"sections": ["next"]}, routine_groups={"Evening": ["Journal"]})
        self.assertIn("1:00–1:30 PM – Journal", text)


class LookScopeTests(FormatCase):
    def test_look_schedule_returns_text_format_and_items(self):
        set_debug_time(at("10:10"))
        self.add("a", "Review the notes", "10:00", "10:30")
        self.add("b", "Call the plumber", "11:00", "11:30")
        plan, pending = self.sched.build_day_plan(DAY)
        pt = PlanTools(plan, pending, self.sched)
        ctx = VerbContext(scheduler=self.sched, brain="gemini", plan_tools=pt, assistant_tools=pt.assistant)
        data = v_look({"scope": "schedule"}, ctx, undo_id="", dry_run=False)["data"]
        self.assertEqual(data["scope"], "schedule")
        self.assertIn("Now:\n10:00–10:30 AM – Review the notes", data["text"])
        self.assertEqual(data["format"], DEFAULT_SCHEDULE_FORMAT)
        self.assertEqual(data["items"]["now"][0]["title"], "Review the notes")
        self.assertIn("if_time", data)

    def test_look_schedule_follows_the_stored_format(self):
        set_debug_time(at("10:10"))
        self.add("a", "Review the notes", "10:00", "10:30")
        save_schedule_format(self.db, {"sections": ["next"], "clock_12h": False})
        plan, pending = self.sched.build_day_plan(DAY)
        pt = PlanTools(plan, pending, self.sched)
        ctx = VerbContext(scheduler=self.sched, brain="gemini", plan_tools=pt, assistant_tools=pt.assistant)
        data = v_look({"scope": "schedule"}, ctx, undo_id="", dry_run=False)["data"]
        self.assertTrue(data["text"].startswith("Next:"))
        self.assertFalse(data["format"]["clock_12h"])

    def test_schedule_data_matches_render(self):
        plan = self.plan()
        d = schedule_data(plan, at("10:10"))
        self.assertEqual(d["text"], render_schedule(plan, at("10:10")))

    def test_look_schedule_works_through_verb_dispatch(self):
        set_debug_time(at("10:10"))
        self.add("a", "Review the notes", "10:00", "10:30")
        plan, pending = self.sched.build_day_plan(DAY)
        pt = PlanTools(plan, pending, self.sched)
        ctx = VerbContext(scheduler=self.sched, brain="gemini", plan_tools=pt, assistant_tools=pt.assistant)
        res = run_verb("look", {"scope": "schedule"}, ctx)
        self.assertTrue(res["ok"], res)
        self.assertIn("Review the notes", res["data"]["text"])


if __name__ == "__main__":
    unittest.main()
