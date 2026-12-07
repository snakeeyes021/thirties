"""A placement inside an item whose end moved this turn is offered a time clear of what was pushed behind it too.

In one round of calls the stencil burning is given a later end and what follows slides later, so Python moves the
ink-mixing workshop to where the burning now ends. Another call puts the squeegee sorting at the burning's old end,
which is inside it now. The result offered the first block after the burning, which is where the workshop now sits.
It now offers the first block clear of the burning and of what needs attention right behind it. A background item
or one a sharing rule lets share time doesn't push that further; with nothing right behind, it reads as before.

On invented items only: a screen-printing shop.
"""

import unittest

from tests.fixtures import at
from tests.test_today import TodayTestCase
from thirties_core.astronomy import set_debug_time
from thirties_core.clock import format_clock, thirty_ceil
from thirties_core.joplin_writeback import current_turn
from thirties_core.plan_log import model_call
from thirties_core.plan_tools import NOT_DONE
from thirties_core.sharing import SharingRules

BURN, INK = "Burn the screen stencils", "Ink-mixing workshop"
SORT, FILES = "Sort the squeegees", "Downloading the artwork files"
WORDS = "Stencil burning wants until 4:41 and the ink-mixing workshop slides later; squeegee sorting comes in at " \
        "ten past four."


class PrintShop(TodayTestCase):

    def setUp(self):
        super().setUp()
        self.put(BURN, "3:13 PM", "40 min")
        self.put(SORT, "8:13 PM", "15 min")
        set_debug_time(at("15:04"))

    def put(self, title, start, length):
        out = self.t.execute("add_event", {"title": title, "start": start, "duration": length})
        self.assertFalse(out.startswith(NOT_DONE), out)

    def span(self, title):
        return next(s for s in self.t.day_plan.spans if s.title == title)

    def round_of_calls(self, words=WORDS):
        """The burning's new end (what follows slides later) and the sorting from its old end, in one round."""
        self.t.user_message = words
        token = current_turn.set(f"[app] {words}")
        try:
            with model_call():
                burned = self.t.execute("update_event", {"event": BURN, "end": "4:41 PM", "push_later": True})
                placed = self.t.execute("update_event", {"event": SORT, "start": "4:10 PM", "because": words})
        finally:
            current_turn.reset(token)
            self.t.user_message = None
        self.assertFalse(burned.startswith(NOT_DONE), burned)
        self.assertFalse(placed.startswith(NOT_DONE), placed)
        return burned, placed

    def first_block_after(self, title):
        return format_clock(thirty_ceil(self.span(title).end_dt))


class TestClearOfWhatWasPushedBehind(PrintShop):

    def test_the_offer_is_clear_of_the_workshop_too(self):
        self.put(INK, "4:06 PM", "70 min")
        burned, placed = self.round_of_calls()
        workshop = self.span(INK)
        self.assertEqual(workshop.start_dt, thirty_ceil(self.span(BURN).end_dt))  # pushed right behind the burning
        self.assertIn(f"{SORT} at 4:10 PM is inside it", placed)
        self.assertIn(f"If it was to come after {BURN}, move it to 6:30 PM now", placed)
        self.assertNotIn(f"move it to {format_clock(workshop.start_dt)} now", placed)

    def test_nothing_is_moved_by_itself(self):
        self.put(INK, "4:06 PM", "70 min")
        self.round_of_calls()
        self.assertEqual(self.span(SORT).start_dt, at("16:10"))


class TestAsBefore(PrintShop):

    def test_nothing_right_behind_the_burning(self):
        _, placed = self.round_of_calls()
        self.assertIn(f"move it to {self.first_block_after(BURN)} now", placed)

    def test_a_background_item_right_behind_does_not_count(self):
        self.put(FILES, "4:06 PM", "70 min")
        _, placed = self.round_of_calls()
        self.assertEqual(self.span(FILES).start_dt, thirty_ceil(self.span(BURN).end_dt))
        self.assertIn(f"move it to {self.first_block_after(BURN)} now", placed)

    def test_a_sharing_rule_lets_the_sorting_share_the_workshop(self):
        SharingRules(self.t._state_db).set(SORT, INK, True)
        self.put(INK, "4:06 PM", "70 min")
        _, placed = self.round_of_calls()
        self.assertIn(f"move it to {self.first_block_after(BURN)} now", placed)


if __name__ == "__main__":
    unittest.main()
