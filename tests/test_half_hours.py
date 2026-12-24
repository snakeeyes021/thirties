"""Short items and routine steps stay inside a half hour: the verbs say when one doesn't and keep the time they were
given, the assistants are told the rule, and the evals count what slips through. Invented items and times only."""

import re
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from tests.fixtures import at
from tests.half_hours import half_hour_facts
from tests.test_verbs_hands import HandsBase, _dt
from thirties_core.half_hours import crosses, line_crossed
from thirties_core.models import EventSpan, SpanCategory, SpanStatus

CORE = Path(__file__).resolve().parent.parent / "thirties_core"


def item(start, end, **kw) -> EventSpan:
    return EventSpan(kw.pop("sid", "x"), kw.pop("title", "Wax the skis"), at(start), at(end),
                     kw.pop("cat", SpanCategory.ACTIVITY), **kw)


class WhatCrosses(unittest.TestCase):

    def test_a_short_item_across_a_line(self):
        self.assertEqual(crosses(item("14:20", "14:40")), at("14:30"))
        self.assertEqual(crosses(item("14:50", "15:01")), at("15:00"))
        for start, end in (("14:00", "14:29"), ("14:10", "14:30"), ("14:30", "14:45")):  # up to the line is inside
            self.assertIsNone(crosses(item(start, end)), (start, end))

    def test_a_single_item_of_half_an_hour_or_more_may(self):
        self.assertIsNone(crosses(item("14:15", "14:45")))
        self.assertIsNone(crosses(item("14:15", "16:00")))

    def test_a_routine_step_touches_no_more_half_hours_than_it_needs(self):
        self.assertEqual(line_crossed(at("14:15"), at("14:45"), routine_step=True), at("14:30"))
        self.assertIsNone(line_crossed(at("14:00"), at("14:30"), routine_step=True))
        self.assertIsNone(line_crossed(at("14:00"), at("14:45"), routine_step=True))  # too long for one

    def test_times_that_arent_thirties_own_are_left_alone(self):
        self.assertIsNone(crosses(item("14:20", "14:40", given_start=at("14:20"))))
        self.assertIsNone(crosses(item("14:20", "14:40", exact_time=True)))
        self.assertIsNone(crosses(item("14:20", "14:40", cat=SpanCategory.CALENDAR, source="calendar")))


class TheVerbsSaySoAndMoveNothing(HandsBase):

    def crossing(self, report):
        return [n for n in report["notes"] if "half-hour line" in n]

    def test_place_keeps_the_time_and_says_it_crosses(self):
        r = self.call("place", {"title": "Wax the skis", "start": "14:20", "minutes": 20, "overlap": "leave"})
        s, = self.spans_titled("Wax the skis")
        self.assertEqual((s.start_dt, s.end_dt), (_dt(14, 20), _dt(14, 40)))
        note, = self.crossing(r)
        self.assertIn("Wax the skis (14:20-14:40) crosses the 14:30 half-hour line", note)

    def test_change_keeps_the_time_and_says_it_crosses(self):
        self.seed("wax", "Wax the skis", _dt(14, 0), _dt(14, 20))
        r = self.call("change", {"item": "p:wax", "start": "14:50"})
        s = self.db.get_span("wax")
        self.assertEqual((s.start_dt, s.end_dt), (_dt(14, 50), _dt(15, 10)))
        self.assertEqual(len(self.crossing(r)), 1)
        self.assertEqual(self.crossing(self.call("change", {"item": "p:wax", "start": "15:00"})), [])

    def test_a_dry_run_says_it_too(self):
        r = self.call("place", {"title": "Wax the skis", "start": "14:20", "minutes": 20, "overlap": "leave",
                                "dry_run": True})
        self.assertEqual(len(self.crossing(r)), 1)
        self.assertEqual(self.spans_titled("Wax the skis"), [])

    def test_nothing_is_said_when_theres_nothing_to_settle(self):
        for args in ({"start": "14:00", "minutes": 20}, {"start": "14:15", "minutes": 30},
                     {"start": "14:20", "minutes": 90}, {"start": "14:20", "minutes": 20, "placed_by": "user"},
                     {"start": "14:20", "minutes": 20, "exact_time": True}):
            r = self.call("place", {"title": "Wax the skis", "overlap": "leave", **args})
            self.assertEqual(self.crossing(r), [], args)

    def test_a_change_that_isnt_about_time_doesnt_bring_it_up(self):
        self.seed("wax", "Wax the skis", _dt(14, 20), _dt(14, 40))
        self.assertEqual(self.crossing(self.call("change", {"item": "p:wax", "title": "Wax both skis"})), [])

    def test_a_routine_step_of_half_an_hour_too(self):
        r = self.call("place", {"title": "Check the kiln", "start": "14:15", "minutes": 30, "overlap": "leave"})
        self.assertIn("a routine step", self.crossing(r)[0])

    def test_what_a_change_pushes_along_is_named_as_well(self):
        self.seed("wax", "Wax the skis", _dt(14, 0), _dt(14, 10))
        self.seed("jar", "Label the jars", _dt(14, 10), _dt(14, 25))
        r = self.call("change", {"item": "p:wax", "minutes": 20, "followers": "shift"})
        self.assertEqual(self.db.get_span("jar").start_dt, _dt(14, 20))
        self.assertEqual([n.split(" (")[0] for n in self.crossing(r)], ["Label the jars"])

    def test_a_routine_on_the_half_hour_stays_in_it_and_one_off_it_is_flagged(self):
        r = self.call("routine", {"op": "place", "name": "Kiln room", "parts": [{"start": "14:30"}]})
        self.assertEqual(self.crossing(r), [])
        r = self.call("routine", {"op": "place", "name": "Kiln room", "parts": [{"start": "14:10"}]})
        self.assertEqual(self.spans_titled("Check the kiln")[0].start_dt, _dt(14, 10))  # where it was asked for
        self.assertEqual(len(self.crossing(r)), 1)
        self.assertIn("crosses the 14:30 half-hour line", self.crossing(r)[0])

    def test_a_replan_names_the_ones_it_left_across_a_line(self):
        self.seed("wax", "Wax the skis", _dt(10, 0), _dt(10, 20))
        self.seed("jar", "Label the jars", _dt(10, 30), _dt(10, 50))
        r = self.call("replan", {"mode": "shift", "by": 15, "from": "10:00", "until": "12:00"})
        self.assertEqual(self.db.get_span("wax").start_dt, _dt(10, 15))
        self.assertEqual(len(self.crossing(r)), 2)


class ToldAndCounted(unittest.TestCase):

    def test_both_assistants_are_told_the_rule(self):
        for name in ("agent_demo/job_note.md", "brains/prompts/assistant.md"):
            text = re.sub(r"\s+", " ", (CORE / name).read_text())
            self.assertIn("shorter than 30 minutes never runs across a :00 or :30, unless the user gave its exact time",
                          text)
            self.assertIn("stays together in one half hour", text)

    def test_the_evals_count_what_crosses(self):
        spans = [item("14:20", "14:40", sid="a"),
                 item("15:00", "15:20", sid="b", title="Label the jars"),
                 item("16:15", "17:00", sid="c", title="Sketch the map"),  # long: not one to check
                 item("18:15", "18:45", sid="d", title="Wedge clay", source="routine"),
                 item("19:05", "19:25", sid="e", title="Sweep up", status=SpanStatus.DONE, time_source="reported",
                      planned_start=at("18:50"), planned_end=at("18:50") + timedelta(minutes=20))]
        facts = half_hour_facts(None, [SimpleNamespace(spans=spans)])
        self.assertEqual((facts["half_hour_checked"], facts["half_hour_crossings"]), (4, 3))
        self.assertEqual(facts["half_hour_crossing_examples"][0], "Wax the skis 2:20 PM – 2:40 PM")
        self.assertIn("Sweep up 6:50 PM – 7:10 PM", facts["half_hour_crossing_examples"])  # where it was planned


if __name__ == "__main__":
    unittest.main()
