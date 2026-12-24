"""An item the user asked to see at its clock time (exact_time) shows it in every message and view, not only in the
reply where they asked: bells, reminders, check-ins, summaries, the chat and the prompt. Everything else keeps its
half-hour blocks.

Invented items and times only: a ferry at 6:50 PM, and ordinary evening things around it."""

import re
import unittest
from datetime import timedelta

from tests.fixtures import at, make_scheduler
from tests.test_bell_every_thirty import Day
from tests.test_verbs_hands import HandsBase, _dt
from tests.test_whats_next import WhatsNextCase
from thirties_core.facts import ItemFacts, SpanFacts
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.shown_times import done_when, span_when, start_exact

FERRY = "Board the island ferry"


def ferry(start="18:50", end="19:20", day=0, sid="ferry") -> EventSpan:
    return EventSpan(sid, FERRY, at(start, day), at(end, day), SpanCategory.ACTIVITY)


def mark(db, sid="ferry", on=True) -> None:
    SpanFacts(db).set(sid, ItemFacts(exact_time=on))


class TheMark(unittest.TestCase):

    def setUp(self):
        self.db = make_scheduler().state_db
        self.db.upsert_span(ferry())

    def test_the_mark_comes_with_the_item_and_goes_when_its_taken_off(self):
        self.assertFalse(self.db.get_span("ferry").exact_time)  # no facts kept yet
        self.assertEqual(span_when(self.db.get_span("ferry")), "6:30 PM – 7:30 PM")
        mark(self.db)
        self.assertEqual(span_when(self.db.get_span("ferry")), "6:50 PM – 7:20 PM")
        self.assertTrue(self.db.get_spans_between(at("18:00"), at("20:00"))[0].exact_time)
        mark(self.db, on=False)
        self.assertFalse(start_exact(self.db.get_span("ferry")))

    def test_it_holds_wherever_the_item_moves(self):
        mark(self.db)
        s = self.db.get_span("ferry")
        s.start_dt, s.end_dt = at("20:10"), at("20:40")
        self.db.upsert_span(s)
        self.assertEqual(span_when(self.db.get_span("ferry")), "8:10 PM – 8:40 PM")

    def test_the_item_itself_never_stores_a_second_copy(self):
        mark(self.db)
        self.assertNotIn("exact_time", self.db.get_span("ferry").to_dict())

    def test_ticked_with_no_time_said_it_keeps_its_clock_time(self):
        mark(self.db)
        s = self.db.get_span("ferry")
        s.status, s.time_source = SpanStatus.DONE, "planned"
        self.assertEqual(done_when(s), at("18:50"))
        s.exact_time = False
        self.assertEqual(done_when(s), at("18:30"))

    def test_marked_items_on_other_days_are_found(self):
        self.db.upsert_span(ferry(day=2, sid="later"))
        self.db.upsert_span(ferry(day=3, sid="plain"))
        mark(self.db, "later")
        self.assertEqual([s.id for s in self.db.get_exact_spans(at("00:00"))], ["later"])


class Bells(Day):

    def test_the_bell_says_the_clock_time_of_a_marked_item_only(self):
        self.add(ferry())
        self.add(EventSpan("p", "Pack the thermos", at("18:20"), at("18:30"), SpanCategory.ACTIVITY))
        self.ask("18:00", "18:35")
        self.assertEqual(self.bells(), ["🔔 6:00 PM: Pack the thermos", f"🔔 6:30 PM: {FERRY}"])
        mark(self.sched.state_db)
        self.out.clear()
        self.svc._manager = None
        self.svc._remember("starts_announced", {}, at("18:30"))
        self.ask("18:30", "18:30")
        self.assertEqual(self.bells(), [f"🔔 6:30 PM: {FERRY} at 6:50 PM"])

    def sent(self, text, kind="reminder"):
        self.out.clear()
        self.svc.send(text, kind, now=at("16:02"))
        return self.out[-1][1]

    def test_no_message_the_app_sends_rounds_a_marked_time(self):
        self.add(ferry())
        said = f"⏰ Reminder: {FERRY} at 6:50 PM."
        self.assertNotIn("6:50", self.sent(said))
        mark(self.sched.state_db)
        self.svc._manager = None
        self.assertIn("at 6:50 PM", self.sent(said))
        self.assertIn("at 6:50 PM", self.sent("👋 Did you pack for the ferry at 6:50 PM?", "checkin"))
        self.assertNotIn("4:10", self.sent("Letter the cartouche at 4:10 PM."))  # an ordinary item: its block

    def test_a_marked_item_on_another_day_too(self):
        self.add(ferry(day=2))
        self.assertNotIn("6:50", self.sent("The ferry is Saturday at 6:50 PM."))
        mark(self.sched.state_db)
        self.assertIn("at 6:50 PM", self.sent("The ferry is Saturday at 6:50 PM."))


class Summaries(WhatsNextCase):

    def setUp(self):
        super().setUp()
        self.sched.state_db.upsert_span(EventSpan("ferry", FERRY, at("22:10"), at("22:40"), SpanCategory.ACTIVITY))
        self.manager.refresh()

    def test_the_rest_of_today_opens_the_row_at_its_clock_time(self):
        from thirties_core.whats_next import render
        self.assertIn(f"10:00 PM – {FERRY}", render(self.manager.day_plan, at("17:10")))
        mark(self.sched.state_db)
        self.manager.refresh()
        text = render(self.manager.day_plan, at("17:10"))
        self.assertIn(f"10:10 PM – {FERRY}", text)
        self.assertNotIn("10:00 PM", text)
        self.assertIn("6:00 PM – Dinner", text)

    def test_beside_an_ordinary_item_it_says_its_own_time_in_the_row(self):
        from thirties_core.messages import schedule_rows
        mark(self.sched.state_db)
        self.sched.state_db.upsert_span(EventSpan("tea", "Rinse the teapot", at("22:00"), at("22:05"), SpanCategory.TASK))
        self.manager.refresh()
        rows = "\n".join(schedule_rows(self.manager.day_plan, at("22:00")))
        self.assertIn("- 10:00 PM –", rows)
        self.assertIn(f"{FERRY} at 10:10 PM", rows)

    def test_also_moved_and_where_it_went(self):
        from thirties_core.messages import carried_where
        from thirties_core.whats_next import _moved_line
        mark(self.sched.state_db)
        self.manager.refresh()
        plan = self.manager.day_plan
        s = next(s for s in plan.spans if s.id == "ferry")
        self.assertEqual(_moved_line([s], plan, "later"), f"Also moved: {FERRY}, now 10:10 PM")
        self.assertEqual(carried_where(plan, {"title": FERRY}), "today at 10:10 PM")

    def test_a_later_reply_keeps_the_time_without_the_user_saying_it_again(self):
        self.assertNotIn("10:10", self.turn("The ferry's at 10:10 PM.", said="when's the ferry?"))
        mark(self.sched.state_db)
        self.manager.refresh()
        self.assertIn("The ferry's at 10:10 PM.", self.turn("The ferry's at 10:10 PM.", said="when's the ferry?"))
        self.assertNotIn("8:10", self.turn("The movie's at 8:10 PM.", said="and the movie?"))

    def test_asked_once_through_the_tool_it_holds_from_then_on(self):
        self.turn('CALL change {"item": "ferry", "exact_time": true}', "Ferry's at 10:10 PM.",
                  said="show me the clock time on the ferry")
        self.assertTrue(next(s for s in self.manager.day_plan.spans if s.id == "ferry").exact_time)
        self.assertIn(f"10:10 PM – {FERRY}", self.turn('CALL record {"item": "feed", "status": "done"}', "Noted.",
                                                       said="fed the cat"))

    def test_the_model_sees_the_mark(self):
        mark(self.sched.state_db)
        self.manager.refresh()
        self.assertIn(f"{FERRY}", self.manager.tools.schedule_text())
        self.assertIn("10:10 PM – 10:40 PM", self.manager.tools.schedule_text())
        self.assertNotIn("5:15", self.manager.tools.schedule_text())  # an ordinary item's minutes stay out


class ThroughTheVerbs(HandsBase):

    def test_placed_marked_and_moved_to_another_day(self):
        placed = self.call("place", {"title": FERRY, "start": "18:50", "minutes": 30, "overlap": "leave",
                                     "exact_time": True})
        sid = next(c["id"][2:] for c in placed["changed"] if c["kind"] == "plan")
        self.assertEqual(span_when(self.db.get_span(sid)), "6:50 PM – 7:20 PM")
        self.call("change", {"item": f"p:{sid}", "day": "tomorrow", "start": "19:10"})
        kept = self.db.get_span(sid)
        self.assertEqual((kept.start_dt, span_when(kept)), (_dt(19, 10) + timedelta(days=1), "7:10 PM – 7:40 PM"))

    def test_a_time_alone_is_never_a_request_to_see_it(self):
        self.ctx.message = "show me the exact minute"  # the user's words decide nothing in code: the call does
        placed = self.call("place", {"title": "Oil the oars", "start": "18:50", "minutes": 10, "overlap": "leave"})
        sid = next(c["id"][2:] for c in placed["changed"] if c["kind"] == "plan")
        self.assertFalse(self.db.get_span(sid).exact_time)
        self.assertEqual(span_when(self.db.get_span(sid)), "6:30 PM – 7:00 PM")

    def test_both_assistants_are_told_how_to_mark_it(self):
        from pathlib import Path
        core = Path(__file__).resolve().parent.parent / "thirties_core"
        for name in ("agent_demo/job_note.md", "brains/prompts/assistant.md"):
            text = re.sub(r"\s+", " ", (core / name).read_text())
            self.assertRegex(text, r"asks to see the clock time for an item, pass .{0,3}exact_time")


if __name__ == "__main__":
    unittest.main()
