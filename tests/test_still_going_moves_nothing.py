"""Noting that something is under way moves nothing: a replan comes only when the user asks for one.

The user says an item is still going, or that they are doing it now before its time: Thirties notes the fact (when it
was going, and the end they expect) and that is all. The item is never stretched, no other item moves or is dropped,
and the later checks (each turn and the background service) don't stretch it either. A replan is the user's to ask
for. An invented morning: a shower, a packed run of items after it, a meal and a fixed block."""

import unittest

from tests.fixtures import at
from tests.test_make_way import Case, add, span, tools_for
from thirties_core.astronomy import set_debug_time
from thirties_core.in_progress import IN_PROGRESS_TOOL_SPECS
from thirties_core.models import SpanStatus
from thirties_core.plan_tools import NOT_DONE, TOOL_SPECS


def morning():
    t = tools_for(now="07:30")
    add(t, "Shower", "8:00 AM", 30)
    add(t, "Journal", "8:30 AM", 30)
    add(t, "Errands", "9:30 AM", 30)
    add(t, "Breakfast", "10:00 AM", 30)
    add(t, "Sketching", "11:00 AM", 60)
    add(t, "Laundry", "1:00 PM", 60)
    add(t, "Pottery class", "2:00 PM", 120, fixed=True)
    return t


def plan_of(t):
    """Times and status of every item, to compare."""
    return {s.id: (s.title, s.start_dt, s.end_dt, s.status) for s in t.day_plan.spans}


def at_time(t, clock):
    set_debug_time(at(clock))
    t.assistant.settle_moot()  # each check: the background service and each turn do this


class StillGoingMovesNothing(Case):

    def test_saying_it_is_still_going_changes_no_times(self):
        for said in ({}, {"until": "9:15 AM"}, {"length": "2 hours"}):
            with self.subTest(said=said):
                t = morning()
                set_debug_time(at("08:25"))
                before = plan_of(t)
                out = t.execute("still_doing", {"event": "Shower", **said})
                self.assertFalse(out.startswith(NOT_DONE), out)
                self.assertEqual(plan_of(t), before)
                shower = span(t, "Shower")
                self.assertEqual((shower.time_source, shower.last_going), ("running", at("08:25")))

    def test_saying_it_again_after_its_end_changes_nothing(self):
        t = morning()
        before = plan_of(t)
        for clock in ("08:25", "08:50", "09:40", "11:00"):
            set_debug_time(at(clock))
            t.execute("still_doing", {"event": "Shower"})
            self.assertEqual(plan_of(t), before, clock)
        self.assertEqual(span(t, "Shower").last_going, at("11:00"))  # the latest time it was going is on record

    def test_later_checks_never_stretch_it_or_move_anything(self):
        t = morning()
        before = plan_of(t)
        set_debug_time(at("11:50"))
        t.execute("still_doing", {"event": "Sketching"})
        for clock in ("12:10", "12:40", "13:10", "15:00", "17:00"):
            at_time(t, clock)
            self.assertEqual(plan_of(t), before, clock)
        sketching = span(t, "Sketching")
        self.assertEqual((sketching.status, sketching.time_source), (SpanStatus.PLANNED, "running"))

    def test_the_background_check_moves_nothing_either(self):
        from thirties_core.in_progress import tick
        t = morning()
        before = plan_of(t)
        set_debug_time(at("11:50"))
        t.execute("still_doing", {"event": "Sketching"})
        for clock in ("12:10", "12:40", "13:10"):
            set_debug_time(at(clock))
            self.assertEqual(tick(t, t.day_plan, at(clock)), [])
            self.assertEqual(plan_of(t), before, clock)

    def test_doing_it_now_before_its_time_moves_nothing(self):
        t = morning()
        set_debug_time(at("10:10"))
        before = plan_of(t)
        out = t.execute("still_doing", {"event": "Laundry"})
        self.assertIn("Laundry started at 10:10", out)
        self.assertEqual(plan_of(t), before)
        laundry = span(t, "Laundry")
        self.assertEqual((laundry.actual_start, laundry.last_going), (at("10:10"), at("10:10")))
        at_time(t, "12:00")
        self.assertEqual(plan_of(t), before)

    def test_a_length_from_when_it_began_moves_nothing(self):
        t = morning()
        set_debug_time(at("10:10"))
        before = plan_of(t)
        t.execute("still_doing", {"event": "Errands", "length": "3 hours"})
        self.assertEqual(plan_of(t), before)
        self.assertEqual(span(t, "Errands").expected_end, at("12:30"))  # the end they expect is only on record

    def test_done_by_itself_still_finishes_and_moves_nothing_else(self):
        t = morning()
        set_debug_time(at("08:05"))
        t.execute("still_doing", {"event": "Shower", "until": "9:00 AM", "auto_done": True})
        others = {k: v for k, v in plan_of(t).items() if v[0] != "Shower"}
        at_time(t, "08:50")
        self.assertEqual(span(t, "Shower").status, SpanStatus.PLANNED)
        at_time(t, "09:05")
        shower = span(t, "Shower")
        self.assertEqual((shower.status, shower.actual_end), (SpanStatus.DONE, at("09:00")))
        self.assertEqual({k: v for k, v in plan_of(t).items() if v[0] != "Shower"}, others)

    def test_doing_now_on_an_item_already_under_way_only_notes_it(self):
        t = morning()
        set_debug_time(at("08:00"))
        t.execute("doing_now", {"item": "Shower"})  # the first time it begins: the older, accepted behaviour
        began = span(t, "Shower").actual_start
        before = plan_of(t)
        set_debug_time(at("08:40"))
        out = t.execute("doing_now", {"item": "Shower"})  # said again later: only noted
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertEqual(plan_of(t), before)
        self.assertNotIn("moved", out)
        shower = span(t, "Shower")
        self.assertEqual((shower.actual_start, shower.last_going), (began, at("08:40")))
        out = t.execute("doing_now", {"item": "Shower", "until": "9:50 AM"})
        self.assertEqual(plan_of(t), before)
        self.assertEqual(span(t, "Shower").expected_end, at("09:50"))

    def test_a_refusal_for_an_item_under_way_moves_nothing(self):
        t = morning()
        set_debug_time(at("08:00"))
        t.execute("doing_now", {"item": "Shower"})
        shower = span(t, "Shower")
        kept = (shower.actual_start, shower.last_going)
        before = plan_of(t)
        set_debug_time(at("08:40"))
        out = t.execute("doing_now", {"item": "Shower", "until": "8:30 AM"})  # an end already gone by: refused
        self.assertEqual(plan_of(t), before)
        self.assertEqual((shower.actual_start, shower.last_going), kept)
        self.assertFalse(out.startswith("Shower started"), out)
        self.assertNotIn("moved", out)

    def test_saying_it_again_keeps_done_by_itself(self):
        t = morning()
        set_debug_time(at("08:05"))
        t.execute("still_doing", {"event": "Shower", "until": "9:00 AM", "auto_done": True})
        set_debug_time(at("08:40"))
        t.execute("doing_now", {"item": "Shower"})
        self.assertEqual(span(t, "Shower").time_source, "auto_done")

    def test_an_item_planned_for_later_that_starts_now_moves_nothing(self):
        t = morning()
        set_debug_time(at("08:00"))  # Journal is planned for 8:30; the shower overlaps it, which is fine
        before = plan_of(t)
        out = t.execute("doing_now", {"item": "Journal"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertEqual(plan_of(t), before)  # nothing moved, nothing stretched, nothing dropped
        journal = span(t, "Journal")
        self.assertEqual((journal.start_dt, journal.end_dt), (at("08:30"), at("09:00")))
        self.assertEqual(journal.actual_start, at("08:00"))  # the start is recorded as a fact
        self.assertIn("started at", out)
        self.assertNotIn("moved", out)
        at_time(t, "08:20")  # and the later checks leave it be
        at_time(t, "09:30")
        self.assertEqual(plan_of(t), before)

    def test_a_new_item_said_with_doing_now_is_added_and_nothing_else_moves(self):
        t = morning()
        set_debug_time(at("08:00"))
        before = plan_of(t)
        out = t.execute("doing_now", {"item": "Watering the ferns", "length": "20 min"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        added = [s for s in t.day_plan.spans if s.title == "Watering the ferns"]
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0].actual_start, at("08:00"))
        self.assertEqual({k: v for k, v in plan_of(t).items() if k != added[0].id}, before)
        self.assertNotIn("moved Shower", out)

    def test_a_rest_they_ask_for_now_still_takes_its_time(self):
        """Rests are the exception to the rule."""
        t = morning()
        set_debug_time(at("08:05"))
        before = span(t, "Journal").start_dt
        out = t.execute("doing_now", {"item": "Rest", "duration": "1 hour"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        rest = span(t, "Rest")
        self.assertEqual(rest.actual_start, at("08:05"))
        journal = span(t, "Journal")
        self.assertNotEqual(journal.start_dt, before)
        self.assertGreaterEqual(journal.start_dt, rest.end_dt)
        self.assertNotIn("nothing else moved", out)

    def test_the_tool_text_promises_no_stretching_or_moving(self):
        spec = next(s for s in IN_PROGRESS_TOOL_SPECS if s["name"] == "still_doing")
        text = (spec["description"] + " " + " ".join(spec["parameters"].values())).lower()
        for promise in ("stretch", "moves along", "move along", "pushes"):
            self.assertNotIn(promise, text)
        self.assertIn("changes nothing", text)

    def test_the_doing_now_text_promises_no_moving(self):
        spec = next(s for s in TOOL_SPECS if s["name"] == "doing_now")
        text = (spec["description"] + " " + " ".join(spec["parameters"].values())).lower()
        for promise in ("moves to the first free", "moves after", "comes to now", "make room"):
            self.assertNotIn(promise, text)
        self.assertIn("nothing else moves", text)
        self.assertIn("rests are different", text)  # a rest they ask for is the only thing that makes room

    def test_a_replan_the_user_asks_for_still_works(self):
        t = morning()
        set_debug_time(at("08:25"))
        t.execute("still_doing", {"event": "Shower"})
        before = plan_of(t)
        out = t.execute("push_back", {"by": "1 hour"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertNotEqual(plan_of(t), before)  # asked for, so it moves


if __name__ == "__main__":
    unittest.main()
