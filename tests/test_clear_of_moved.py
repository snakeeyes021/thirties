"""The sharing note names an item that got its time earlier in the same message, and when the placement is clear of it.

A bindery's afternoon, invented. The signature sewing is given a later end and what follows slides later
(push_later), so Python moves the marbling demo along behind it. In the same message the bindery close is put where
the sewing now ends, which is where the demo now sits. Its result says the demo was moved this turn and from when the close is clear of it (past
any item needing attention right behind it), and leaves the choice to the model: nothing is moved by itself. The
two steps of the close move as one part and are told once.
"""

import unittest

from tests.fixtures import at
from tests.test_routines import RoutineCase, TITLES
from thirties_core.astronomy import set_debug_time
from thirties_core.clock import format_clock, thirty_ceil
from thirties_core.plan_log import model_call
from thirties_core.plan_tools import NOT_DONE
from thirties_core.sharing import SharingRules

STEPS = ["Square the press boards", "Wax the bone folders"]
SEW, DEMO = "Sew the book signatures", "Marbling demo"
CLASS, SCANS = "Spine-gluing class", "Rendering the catalogue scans"
LONGER = "Signature sewing needs until 5:03, so the marbling demo slides later. Bindery close next, please."


class BinderyDay(RoutineCase):

    def setUp(self):
        super().setUp()
        TITLES["n_bindery"] = "Bindery close"
        self.addCleanup(TITLES.pop, "n_bindery", None)
        self.api.notes["n_bindery"] = {"id": "n_bindery", "body": "".join(f"- [ ] {s}\n" for s in STEPS)}
        self.catalog.set_role("n_bindery", "routine", "Bindery close")
        self.api.notes["n_routine"]["body"] = ""
        self.api.notes["n_clean"]["body"] = ""
        self.t = self.tools_for(self.t.day_plan.target_date)
        put = self.t.execute("put_routine", {"routine": "Bindery close",
                                             "parts": [{"start": "8:41 PM", "items": STEPS}]})
        self.assertFalse(put.startswith(NOT_DONE), put)
        self.plan(SEW, "3:12 PM", "45 min")
        self.plan(DEMO, "4:44 PM", "25 min")
        set_debug_time(at("13:34"))

    def plan(self, title, start, length):
        out = self.t.execute("add_event", {"title": title, "start": start, "duration": length})
        self.assertFalse(out.startswith(NOT_DONE), out)

    def span(self, title):
        found = [s for s in self.t.day_plan.spans if s.title == title]
        self.assertEqual(len(found), 1, title)
        return found[0]

    def message(self, words, *calls):
        """The user's words, then the model's calls for them, in order; their results."""
        self.t.user_message = words
        try:
            with model_call():
                return [self.t.execute(tool, args) for tool, args in calls]
        finally:
            self.t.user_message = None

    def lengthen_and_follow(self, words=LONGER, step=STEPS[0]):
        sewn, closed = self.message(words, ("update_event", {"event": SEW, "end": "5:03 PM", "push_later": True}),
                                    ("update_event", {"event": self.span(step).id, "start": "5:03 PM",
                                                      "because": words}))
        self.assertFalse(sewn.startswith(NOT_DONE), sewn)
        self.assertFalse(closed.startswith(NOT_DONE), closed)
        return sewn, closed


class TestTheOtherItemGotItsTimeThisMessage(BinderyDay):

    def test_the_push_moves_the_demo_and_the_close_hears_when_it_is_clear(self):
        sewn, closed = self.lengthen_and_follow()
        self.assertIn(f"{DEMO} now 5:03 PM", sewn)  # Python moved it, for the sewing's new end
        self.assertIn(f"{DEMO} was moved to 5:03 PM this turn", closed)
        self.assertIn(f"{STEPS[0]} is clear of {DEMO} from 5:30 PM", closed)
        self.assertIn("if it was to come after", closed)
        self.assertIn("move it to 5:30 PM now", closed)
        self.assertIn("if they happen together, leave it", closed)
        self.assertIn("ask the user once", closed)

    def test_nothing_moves_by_itself(self):
        self.lengthen_and_follow()
        self.assertEqual(self.span(STEPS[0]).start_dt, at("17:03"))
        self.assertEqual(self.span(DEMO).start_dt, at("17:03"))

    def test_an_attention_item_right_behind_the_demo_extends_the_clear_time(self):
        self.plan(CLASS, "5:16 PM", "165 min")
        _, closed = self.lengthen_and_follow()
        clear = format_clock(thirty_ceil(self.span(CLASS).end_dt))  # the first block start after the class
        self.assertIn(f"is clear of {DEMO} and {CLASS} from {clear}", closed)
        self.assertIn(f"move it to {clear} now", closed)

    def test_a_background_item_right_behind_the_demo_does_not(self):
        self.plan(SCANS, "5:16 PM", "165 min")
        _, closed = self.lengthen_and_follow()
        self.assertIn(f"is clear of {DEMO} from 5:30 PM", closed)
        self.assertNotIn(SCANS, closed.split("this turn", 1)[1])

    def test_the_model_moving_it_first_counts(self):
        words = "Marbling demo to 5:03 PM please; start the bindery close at that point."
        _, closed = self.message(words, ("update_event", {"event": DEMO, "start": "5:03 PM", "because": words}),
                                 ("update_event", {"event": self.span(STEPS[0]).id, "start": "5:03 PM",
                                                   "because": words}))
        self.assertIn(f"{DEMO} was moved to 5:03 PM this turn", closed)

    def test_an_item_added_in_the_message_was_put_there(self):
        words = "Spine-gluing class is new; slot it where the sewing ends, and the bindery close there too."
        _, closed = self.message(words, ("add_event", {"title": CLASS, "start": "5:03 PM", "duration": "25 min"}),
                                 ("update_event", {"event": self.span(STEPS[0]).id, "start": "5:03 PM",
                                                   "because": words}))
        self.assertIn(f"{CLASS} was put at 5:03 PM this turn", closed)
        self.assertIn(f"is clear of {CLASS} from 5:30 PM", closed)


class TestEarlierMessages(BinderyDay):

    def test_a_move_made_for_an_earlier_message_is_not_this_turn(self):
        first = "Marbling demo: move it to 5:03 PM."
        self.message(first, ("update_event", {"event": DEMO, "start": "5:03 PM", "because": first}))
        later = "Bindery close: 5:03 PM start."
        closed, = self.message(later, ("update_event", {"event": self.span(STEPS[0]).id, "start": "5:03 PM",
                                                        "because": later}))
        self.assertNotIn("this turn", closed)
        self.assertIn(f"push_later=true moves {DEMO} and what follows (ask the user if it isn't clear)", closed)
        self.assertNotIn("clear of", closed)  # the note stays as it was when the other item kept its time


class TestAPartIsToldOnce(BinderyDay):

    def test_the_part_moving_along_gives_one_note(self):
        _, closed = self.lengthen_and_follow()
        self.assertEqual(closed.count("this turn"), 1, closed)
        self.assertIn("moved with it, as one part", closed)

    def test_each_step_in_a_call_of_its_own_still_gives_one(self):
        calls = [("update_event", {"event": SEW, "end": "5:03 PM", "push_later": True})]
        calls += [("update_event", {"event": self.span(s).id, "start": "5:03 PM", "because": LONGER})
                  for s in STEPS]
        results = self.message(LONGER, *calls)
        self.assertEqual(sum(r.count(f"{DEMO} was moved") for r in results), 1, results)

    def test_a_step_is_never_told_it_is_clear_of_its_own_part(self):
        calls = [("update_event", {"event": SEW, "end": "5:03 PM", "push_later": True})]
        calls += [("update_event", {"event": self.span(s).id, "start": "5:03 PM", "because": LONGER})
                  for s in STEPS]
        results = self.message(LONGER, *calls)
        for result, step in zip(results[1:], STEPS):
            self.assertFalse(result.startswith(NOT_DONE), result)
            for mate in (s for s in STEPS if s != step):
                self.assertNotIn(f"{mate} was moved", result)
                self.assertNotIn(f"clear of {mate}", result)
                self.assertNotIn(f"come after {mate}", result)


class TestNoAddition(BinderyDay):

    def test_the_user_said_they_go_together(self):
        _, closed = self.lengthen_and_follow(
            "Sewing until 5:03 and the demo slides later; the bindery close happens during the marbling demo.")
        self.assertNotIn("this turn", closed)
        self.assertNotIn("clear of", closed)

    def test_a_sharing_rule_lets_them_share(self):
        SharingRules(self.t._state_db).set(STEPS[0], DEMO, True)
        _, closed = self.lengthen_and_follow()
        self.assertNotIn("this turn", closed)
        self.assertNotIn("clear of", closed)

    def test_the_moved_item_is_a_background_one(self):
        demo = self.span(DEMO)
        demo.title = SCANS
        self.t._persist(demo)
        sewn, closed = self.lengthen_and_follow()
        self.assertIn(f"{SCANS} now 5:03 PM", sewn)
        self.assertNotIn("this turn", closed)
        self.assertNotIn("clear of", closed)

    def test_changes_outside_a_model_call_are_not_this_turn(self):
        self.t.execute("update_event", {"event": DEMO, "start": "5:03 PM"})
        out = self.t.execute("update_event", {"event": self.span(STEPS[0]).id, "start": "5:03 PM"})
        self.assertNotIn("this turn", out)


if __name__ == "__main__":
    unittest.main()
