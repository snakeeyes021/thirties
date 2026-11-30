"""The turn's facts: before each draft the model reads one line of what this turn changed, what was refused and what
changed earlier in the day, and its reply stands as it wrote it (turn_facts.py).

Invented items only: someone binding a small book at home, with two jobs on the plan at odd times. Each case
scripts the model's calls and replies and asserts what the model was told and what the user gets.
"""

import unittest
from unittest.mock import MagicMock

from tests.fixtures import at
from tests.test_conversation import ConversationTestCase, reply
from thirties_core.astronomy import set_debug_time
from thirties_core.plan_tools import NOT_DONE
from thirties_core.turn_facts import fact_line

SPINE, ENDPAPERS = "Glue the spine", "Trim the endpapers"


class BinderyDay(ConversationTestCase):
    """Two jobs placed before the day's talk began: the spine late morning, the endpapers after lunch."""

    def setUp(self):
        super().setUp()
        set_debug_time(at("09:25"))
        for title, start in ((SPINE, "10:50 AM"), (ENDPAPERS, "1:35 PM")):
            out = self.manager.tools.execute("add_event", {"title": title, "start": start, "duration": "35 min"})
            self.assertFalse(out.startswith(NOT_DONE), out)
        self.spine_at = self.start_of(SPINE)  # where Python placed it (its block)

    def turn(self, said, *model):
        """One user turn with the model's scripted replies: (the reply the user gets, the model calls it took)."""
        self.engine.responses = list(model)
        self.engine.call_history.clear()
        out = self.manager.send_user_message(said)
        return out, len(self.engine.call_history)

    def told(self, call=-1):
        """The fact line the model read on one of this turn's calls."""
        last = str(self.engine.call_history[call][-1].get("content") or "")
        self.assertIn("This turn: ", last)
        return last[last.index("This turn: "):]

    def start_of(self, title):
        return next(s.start_dt for s in self.manager.day_plan.spans if s.title == title)

    def endpapers_off_earlier(self):
        self.turn("the endpapers can wait for another day", reply(f'CALL remove_event {{"event": "{ENDPAPERS}"}}'),
                  reply("Sure, that one is gone from the afternoon."))
        self.assertNotIn(ENDPAPERS, [s.title for s in self.manager.day_plan.spans])


class TestTheLine(BinderyDay):

    def test_before_anything_changed(self):
        out, calls = self.turn("anything before noon?", reply("Just the spine glue, late morning."))
        self.assertEqual(self.told(), "This turn: no change went through.")
        self.assertEqual((out, calls), ("Just the spine glue, late morning.", 1))

    def test_this_turns_change_and_refusal_and_the_earlier_change(self):
        self.endpapers_off_earlier()
        out, calls = self.turn(
            "nudge the spine glue to 11:40 and drop the headband sewing",
            reply(f'CALL update_event {{"event": "{SPINE}", "start": "11:40 AM"}}\n'
                  'CALL remove_event {"event": "Sew the headbands"}'),
            reply("The spine glue is at 11:40 now; I couldn't find any headband sewing to drop."))
        self.assertEqual(self.start_of(SPINE), at("11:40"))
        earlier = " Earlier today: Trim the endpapers taken off the plan."
        self.assertEqual(self.told(0), "This turn: no change went through." + earlier)  # before any call
        line = self.told(1)  # read before the reply
        self.assertTrue(line.startswith(
            "This turn: Glue the spine moved, now at 11:40 AM; refused: Sew the headbands: "), line)
        self.assertTrue(line.endswith("; nothing else changed." + earlier), line)
        self.assertEqual(calls, 2)
        self.assertEqual(out, "The spine glue is at 11:40 now; I couldn't find any headband sewing to drop.")

    def test_an_item_put_back_as_it_was_changed_nothing(self):
        out, _ = self.turn("spine glue at 11:40, no wait, leave it",
                           reply(f'CALL update_event {{"event": "{SPINE}", "start": "11:40 AM"}}\n'
                                 f'CALL update_event {{"event": "{SPINE}", "start": "{self.spine_at:%-I:%M %p}"}}'),
                           reply("Left where it was."))
        self.assertEqual(self.start_of(SPINE), self.spine_at)
        self.assertEqual(self.told(1), "This turn: no change went through.")

    def test_a_change_off_the_plan_is_said_by_its_call(self):
        tools = MagicMock()
        tools.day_plan.get_span.side_effect = KeyError
        messages = [{"role": "user", "content": "awl sharpener for the shopping list"},
                    {"role": "assistant", "content": "", "tool_calls": [
                        {"name": "add_to_list", "arguments": {"item": "Awl sharpener"}}]},
                    {"role": "tool", "name": "add_to_list", "content": "Added Awl sharpener to Shopping."}]
        from thirties_core.turn_facts import NOTHING_ELSE, OPENER
        line = fact_line(tools, messages, 1, -1)
        self.assertTrue(line.startswith(OPENER + "add_to_list "), line)
        self.assertIn("Awl sharpener", line)
        self.assertTrue(line.endswith(NOTHING_ELSE + "."), line)


class TestTheModelsReplyStands(BinderyDay):

    def test_a_reply_about_an_earlier_turns_change_is_kept_as_written(self):
        self.endpapers_off_earlier()
        said = "The endpapers came off when you asked a little while ago, so after lunch is open."
        out, calls = self.turn("anything after lunch?", reply(said), reply("unused"), reply("unused"))
        self.assertEqual((out, calls), (said, 1))  # no send-back, no fixed line in its place
        self.assertEqual(self.told(), "This turn: no change went through. "
                                      "Earlier today: Trim the endpapers taken off the plan.")

    def test_a_false_claim_goes_out_as_the_model_wrote_it(self):
        said = "I've pushed the spine glue later for you."
        out, calls = self.turn("is the spine glue still on?", reply(said), reply("unused"), reply("unused"))
        self.assertEqual((out, calls), (said, 1))  # the model had the facts; Python gives no verdict
        self.assertEqual(self.start_of(SPINE), self.spine_at)
        self.assertEqual(self.told(), "This turn: no change went through.")


class TestNeverShown(BinderyDay):

    def test_it_is_never_kept_shown_or_fed_back(self):
        self.endpapers_off_earlier()
        self.turn("anything after lunch?", reply("After lunch is open."))
        kept = [str(m.get("content") or "") for m in self.manager.brain.messages]
        self.assertFalse(any("This turn: " in t for t in kept))
        self.turn("thanks", reply("Any time."))
        sent = [str(m.get("content") or "") for m in self.engine.call_history[-1]]
        self.assertEqual(sum("This turn: " in t for t in sent), 1)  # this turn's own line, last, and no older one
        self.assertIn("This turn: ", sent[-1])

    def test_a_copy_in_the_reply_is_taken_out(self):
        out, _ = self.turn("is the spine glue still on?",
                           reply("This turn: no change went through.\nYes, the spine glue is still late morning."))
        self.assertEqual(out, "Yes, the spine glue is still late morning.")


class WithBookkeeping:
    def setUp(self):
        super().setUp()
        self.manager.scheduler.config.assistant.turn_bookkeeping = True


class TestTheLineWithBookkeeping(WithBookkeeping, TestTheLine):
    pass


class TestTheModelsReplyStandsWithBookkeeping(WithBookkeeping, TestTheModelsReplyStands):
    pass


class TestNeverShownWithBookkeeping(WithBookkeeping, TestNeverShown):
    pass


if __name__ == "__main__":
    unittest.main()
