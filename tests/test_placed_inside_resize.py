"""A placement that counted on an end a call beside it has just moved is told so.

The calls of one round are written before any result is read. One gives an item a new length, the next places another
item from the first one's old end, and it lands inside. The second result now says that the end moved this turn and
from when the item is clear. Whether the two were to follow or to share stays the model's reading: nothing is moved.

On invented items only: a model railway society's workroom.
"""

import unittest

from tests.fixtures import at
from tests.test_today import TodayTestCase
from thirties_core.astronomy import set_debug_time
from thirties_core.joplin_writeback import current_turn
from thirties_core.plan_log import model_call
from thirties_core.plan_tools import NOT_DONE

SIGNAL, PLATFORM = "Wire the signal box", "Glue the platform edge"


class Workroom(TodayTestCase):

    def setUp(self):
        super().setUp()
        set_debug_time(at("13:47"))
        for title, start, length in ((SIGNAL, "2:30 PM", "40 min"), (PLATFORM, "10:00 PM", "15 min")):
            out = self.t.execute("add_event", {"title": title, "start": start, "duration": length})
            self.assertFalse(out.startswith(NOT_DONE), out)

    def turn(self, message, *calls):
        """One round of the model's calls for one message of the user's."""
        self.t.user_message = message
        token = current_turn.set(f"[app] {message}")
        try:
            with model_call():
                return [self.t.execute("update_event", args) for args in calls]
        finally:
            current_turn.reset(token)
            self.t.user_message = None

    def span(self, title):
        return next(s for s in self.t.day_plan.spans if s.title == title)


class TestPlacedFromAnEndThatMoved(Workroom):

    def test_the_placement_is_told_the_end_moved_and_when_it_is_clear(self):
        outs = self.turn("wiring runs to a quarter past seven, gluing behind it",
                         {"event": SIGNAL, "end": "7:15 PM"}, {"event": PLATFORM, "start": "5:00 PM"})
        self.assertFalse(outs[1].startswith(NOT_DONE), outs[1])
        self.assertIn(f"{SIGNAL} ended at 3:10 PM", outs[1])
        self.assertIn("until 7:15 PM", outs[1])
        self.assertIn(f"{PLATFORM} at 5:00 PM is inside it", outs[1])
        self.assertIn("move it to 7:30 PM now", outs[1])
        self.assertEqual(self.span(PLATFORM).start_dt, at("17:00"))  # the fact moves nothing by itself

    def test_moved_on_as_told_there_is_nothing_more_to_say(self):
        outs = self.turn("wiring runs to a quarter past seven, gluing behind it",
                         {"event": SIGNAL, "end": "7:15 PM"}, {"event": PLATFORM, "start": "5:00 PM"},
                         {"event": PLATFORM, "start": "7:30 PM"})
        self.assertNotIn("is inside it", outs[2])
        self.assertGreaterEqual(self.span(PLATFORM).start_dt, self.span(SIGNAL).end_dt)

    def test_a_placement_clear_of_the_new_end_hears_nothing(self):
        outs = self.turn("wiring runs to a quarter past seven, gluing at half seven",
                         {"event": SIGNAL, "end": "7:15 PM"}, {"event": PLATFORM, "start": "7:30 PM"})
        self.assertNotIn("is inside it", outs[1])

    def test_a_placement_that_was_inside_the_old_length_too_is_no_stale_end(self):
        outs = self.turn("wiring runs to a quarter past seven, gluing starts when the wiring does",
                         {"event": SIGNAL, "end": "7:15 PM"}, {"event": PLATFORM, "start": "2:30 PM"})
        self.assertNotIn("is inside it", outs[1])

    def test_a_length_given_in_an_earlier_message_is_known_by_now(self):
        self.turn("wiring runs to a quarter past seven", {"event": SIGNAL, "end": "7:15 PM"})
        outs = self.turn("gluing at five", {"event": PLATFORM, "start": "5:00 PM"})
        self.assertNotIn("is inside it", outs[0])

    def test_said_to_go_together_nothing_is_said(self):
        outs = self.turn("wiring runs to a quarter past seven, do the gluing at the same time",
                         {"event": SIGNAL, "end": "7:15 PM"}, {"event": PLATFORM, "start": "5:00 PM"})
        self.assertNotIn("is inside it", outs[1])


if __name__ == "__main__":
    unittest.main()
