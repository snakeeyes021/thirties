"""Guard tests for docs/THE_LINE.md ("the assistant decides, the tools obey").

Two structural invariants are guarded here:
1. Documentation and contract presence: docs/THE_LINE.md exists, is linked from AGENTS.md, and
   carries the audit checklist line.
2. Tool touched-set discipline and turn delivery: write tools touch only what they report, and
   regular user turns reach the model instead of being answered by code shortcuts.

Invented tasks, times, and messages only.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import MagicMock

from tests.fixtures import at
from tests.test_make_way import Case, add, tools_for
from thirties_core.astronomy import set_debug_time
from thirties_core.conversation import ConversationManager
from thirties_core.inference import MockInferenceEngine

REPO_ROOT = Path(__file__).resolve().parent.parent


def _span_snapshot(tools):
    return {
        s.id: (s.title, s.start_dt, s.end_dt, getattr(s.status, "value", str(s.status)))
        for s in tools.day_plan.spans
    }


class TestTheLineDocs(unittest.TestCase):
    def test_the_line_doc_and_agents_link_exist(self):
        line_doc = REPO_ROOT / "docs" / "THE_LINE.md"
        agents_doc = REPO_ROOT / "AGENTS.md"
        self.assertTrue(line_doc.is_file(), "docs/THE_LINE.md must exist")
        line_text = line_doc.read_text(encoding="utf-8")
        self.assertIn("Does this diff make code decide an outcome?", line_text)
        self.assertIn("Code MAY", line_text)
        self.assertIn("Code MAY NOT", line_text)
        self.assertIn("docs/THE_LINE.md", agents_doc.read_text(encoding="utf-8"))


class TestEveryTurnReachesModel(Case):
    """User messages must reach the language model rather than being short-circuited by Python."""

    def _manager_with_spy(self, now="09:15"):
        set_debug_time(at(now))
        t = tools_for(now=now)
        add(t, "Draft budget memo", "9:00 AM", 60)
        add(t, "Water garden", "11:00 AM", 30)
        add(t, "Dentist visit", "2:00 PM", 60, fixed=True)
        engine = MockInferenceEngine(
            responses=[{"role": "assistant", "content": "Noted.", "tool_calls": []}]
        )
        calls = []
        orig_chat = engine.chat

        def spy_chat(*args, **kwargs):
            calls.append((args, kwargs))
            return orig_chat(*args, **kwargs)

        engine.chat = spy_chat
        mgr = ConversationManager(
            t.day_plan, [], [], t.scheduler, inference_engine=engine,
        )
        return mgr, calls

    def test_everyday_turns_reach_the_model(self):
        samples = [
            "Draft budget memo will take two hours.",
            "Started watering the garden at 11:15.",
            "I did not get to the dentist call.",
            "Add guitar practice at 4:00 PM.",
            "Show me the remaining afternoon blocks.",
            "Still working on the draft budget memo.",
            "I'm in the office all day today.",
            "Leave me alone for a few hours.",
            "Note to the devs: spacing looks wide.",
            "Yes",
        ]
        for msg in samples:
            with self.subTest(msg=msg):
                mgr, calls = self._manager_with_spy()
                mgr.send_user_message(msg)
                self.assertGreaterEqual(
                    len(calls), 1, f"Model was bypassed for message: {msg!r}"
                )


class TestTouchedSetDiscipline(Case):
    """Guard for write-tool touched-set accuracy.

    Expanded to cover every write verb as the consolidated verb menu lands.
    """

    def test_still_doing_reports_and_touches_only_named_item(self):
        t = tools_for(now="09:20")
        add(t, "Draft budget memo", "9:00 AM", 60)
        add(t, "Water garden", "10:00 AM", 30)
        before = _span_snapshot(t)
        set_debug_time(at("09:20"))
        out = t.execute("still_doing", {"event": "Draft budget memo"})
        self.assertIn("Draft budget memo", out)
        after = _span_snapshot(t)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
