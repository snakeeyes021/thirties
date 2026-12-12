"""run_moment() hands a moment to the brain: the brain replies with text or [quiet]."""

import unittest
from unittest.mock import MagicMock, patch

from thirties_core.moments import run_moment, run_moment_result, QUIET


def _manager(reply):
    m = MagicMock()
    m.assistant_turn.return_value = reply
    return m


class TestRunMoment(unittest.TestCase):

    def test_non_quiet_text_is_returned(self):
        result = run_moment(_manager("Schedule ready for today."), "morning", "facts")
        self.assertEqual(result, "Schedule ready for today.")

    def test_quiet_returns_empty_string(self):
        result = run_moment(_manager(QUIET), "morning", "facts")
        self.assertEqual(result, "")

    def test_empty_reply_returns_empty_string(self):
        result = run_moment(_manager(""), "morning", "facts")
        self.assertEqual(result, "")

    def test_whitespace_only_reply_returns_empty_string(self):
        result = run_moment(_manager("   \n  "), "stretch_end", "")
        self.assertEqual(result, "")

    def test_brain_unavailable_returns_empty_string(self):
        from thirties_core.turns import BrainUnavailable
        m = MagicMock()
        m.assistant_turn.side_effect = BrainUnavailable("offline")
        result = run_moment(m, "evening", "facts")
        self.assertEqual(result, "")

    def test_transport_failure_prefix_returns_empty_string(self):
        from thirties_core.inference import TRANSPORT_FAILURE_PREFIXES
        m = MagicMock()
        m.assistant_turn.return_value = TRANSPORT_FAILURE_PREFIXES[0] + " connection reset"
        result = run_moment(m, "dropbox", "")
        self.assertEqual(result, "")

    def test_facts_appended_to_prompt(self):
        m = _manager("ok")
        run_moment(m, "wrap_up", "3 items open")
        body = m.assistant_turn.call_args[0][0]
        self.assertIn("3 items open", body)
        self.assertIn("[System check", body)

    def test_empty_facts_not_appended(self):
        m = _manager("ok")
        run_moment(m, "wrap_up", "")
        body = m.assistant_turn.call_args[0][0]
        self.assertNotIn("\n", body)

    def test_unknown_exception_returns_empty_string(self):
        m = MagicMock()
        m.assistant_turn.side_effect = RuntimeError("unexpected")
        result = run_moment(m, "morning", "")
        self.assertEqual(result, "")

    def test_non_string_reply_returns_empty_string(self):
        result = run_moment(_manager({"role": "assistant"}), "morning", "")
        self.assertEqual(result, "")


class TestRunMomentResult(unittest.TestCase):
    """run_moment_result distinguishes quiet (not a failure) from transport failure."""

    def test_normal_text_not_transport_failed(self):
        text, failed = run_moment_result(_manager("All set for the day."), "morning", "")
        self.assertEqual(text, "All set for the day.")
        self.assertFalse(failed)

    def test_quiet_is_not_transport_failed(self):
        text, failed = run_moment_result(_manager(QUIET), "morning", "")
        self.assertEqual(text, "")
        self.assertFalse(failed)

    def test_transport_failure_prefix_is_transport_failed(self):
        from thirties_core.inference import TRANSPORT_FAILURE_PREFIXES
        m = MagicMock()
        m.assistant_turn.return_value = TRANSPORT_FAILURE_PREFIXES[0] + " timed out"
        text, failed = run_moment_result(m, "evening", "")
        self.assertEqual(text, "")
        self.assertTrue(failed)

    def test_brain_unavailable_is_transport_failed(self):
        from thirties_core.turns import BrainUnavailable
        m = MagicMock()
        m.assistant_turn.side_effect = BrainUnavailable("offline")
        text, failed = run_moment_result(m, "stretch_end", "")
        self.assertEqual(text, "")
        self.assertTrue(failed)

    def test_empty_reply_without_hidden_transport_message_is_not_failed(self):
        m = MagicMock()
        m.assistant_turn.return_value = ""
        m.brain.messages = []
        text, failed = run_moment_result(m, "evening", "")
        self.assertEqual(text, "")
        self.assertFalse(failed)

    def test_quiet_moment_rolls_back_messages_and_does_not_persist_them(self):
        from tests.fixtures import DAY, at, make_scheduler
        from thirties_core import morning
        from thirties_core.astronomy import set_debug_time
        from thirties_core.conversation import ConversationManager
        from thirties_core.inference import MockInferenceEngine
        from thirties_core.memory import ConversationStore
        set_debug_time(at("14:00"))
        self.addCleanup(set_debug_time, None)
        sched = make_scheduler()
        morning.mark_done(sched.state_db, DAY, at("08:00"), "in_conversation")
        plan, pending = sched.build_day_plan(DAY)
        engine = MockInferenceEngine()
        mgr = ConversationManager(plan, [], pending, sched, inference_engine=engine, active_notes=[])
        engine.set_next_response({"role": "assistant", "content": "Happy to help.", "tool_calls": []})
        mgr.send_user_message("hello")
        count_before = len(mgr.brain.messages)
        engine.set_next_response({"role": "assistant", "content": QUIET, "tool_calls": []})
        text, failed = run_moment_result(mgr, "dropbox", "Drop box items: l:d1 Check porch light")
        self.assertEqual((text, failed), ("", False))
        self.assertEqual(len(mgr.brain.messages), count_before)
        self.assertFalse(any("[System check" in str(m.get("content", "")) for m in mgr.brain.messages))
        self.assertFalse(any(m.get("content") == QUIET for m in mgr.brain.messages))
        saved = ConversationStore(sched.state_db).latest_for_day(DAY)
        self.assertIsNotNone(saved)
        self.assertFalse(any("[System check" in str(m.get("content", "")) for m in saved.messages))
        self.assertFalse(any(m.get("content") == QUIET for m in saved.messages))


if __name__ == "__main__":
    unittest.main()
