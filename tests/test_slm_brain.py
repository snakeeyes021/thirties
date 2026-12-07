"""SLM brain: basic import and interface checks for the Design C pipeline brain."""

import copy
import json
import unittest
from datetime import timedelta

from tests.fixtures import DAY, FakeJoplinAPI, at, event, line_with, make_scheduler, occupant
from thirties_core.astronomy import set_debug_time
from thirties_core.brains.slm.brain import SlmBrain
from thirties_core.brains.slm.parse import extract_json
from thirties_core.conversation import ConversationManager
from thirties_core.models import TaskItem

TASKS = [
    TaskItem(id="t1", source_notebook="1. Tasks", title="Hardware store help desk", parent_note_title="Errands",
             parent_note_id="n1", section="Active", is_checkbox_item=True),
    TaskItem(id="t2", source_notebook="1. Tasks", title="Write birthday cards",
             parent_note_title="Birthday To-Do", parent_note_id="n4"),
]


def actions(*items):
    return json.dumps({"actions": list(items)})


class FakePipelineRuntime:
    """Stand-in runtime that feeds scripted replies to the pipeline sessions."""

    def __init__(self):
        self.calls = []
        self.device = "cpu"
        self._lock = __import__("threading").Lock()
        self._sessions = {}

    def parser(self, system):
        from thirties_core.brains.slm.runtime import ParserSession
        return _ScriptedSession(self, system)

    def json_call(self, system, user, schema, max_output_tokens=256):
        return {}

    def text_call(self, system, user, max_output_tokens=120):
        return "Happy to help!"

    def open_conversation(self, system):
        return object()

    def send(self, conv, user):
        return ""

    def close_conversation(self, conv):
        pass


class _ScriptedSession:
    """A parser session that returns empty/quiet for all asks."""

    def __init__(self, runtime, system):
        self.runtime = runtime
        self.system = system
        self._replies = []

    def ask(self, user):
        if self._replies:
            return self._replies.pop(0)
        # Default: for READ return unclear+no lenses; for SAY return [quiet]
        if "classify" in self.system.lower() or "read" in self.system.lower():
            return json.dumps({"moment": "unclear", "items": [], "lenses": []})
        return "[quiet]"

    def warm(self):
        pass

    def close(self):
        pass


class SlmTestCase(unittest.TestCase):
    """Base for SLM brain tests; kept for compatibility with other test modules."""

    def setUp(self):
        set_debug_time(at("16:40"))
        self.addCleanup(set_debug_time, None)
        self.rt = FakePipelineRuntime()
        self.sched = make_scheduler([event("dentist", "18:00", "18:30", "Dentist")])
        plan, pending = self.sched.build_day_plan(DAY)
        tasks = [copy.copy(t) for t in TASKS]
        self.m = ConversationManager(plan, tasks, pending, self.sched, active_notes=[],
                                     brain=None, inference_engine=None)
        self.brain = SlmBrain(self.m.tools, tasks=list(tasks), runtime=self.rt)
        self.m.brain = self.brain
        self.m._load(None)


class TestSlmBrainInterface(SlmTestCase):

    def test_brain_name(self):
        self.assertEqual(SlmBrain.brain_name, "slm")

    def test_messages_list(self):
        self.assertIsInstance(self.brain.messages, list)

    def test_reset_clears_messages(self):
        self.brain.messages.append({"role": "user", "content": "hi"})
        self.brain.reset()
        self.assertEqual(len(self.brain.messages), 1)

    def test_ask_json_returns_none_when_runtime_raises(self):
        """ask_json returns None when json_call raises."""
        class _Broken:
            def json_call(self, *a, **k):
                raise RuntimeError("no model")
        brain = SlmBrain(self.m.tools, runtime=_Broken())
        self.assertIsNone(brain.ask_json("sys", "usr"))

    def test_respond_returns_string(self):
        reply = self.brain.respond("hi")
        self.assertIsInstance(reply, str)

    def test_extract_json_works(self):
        self.assertEqual(extract_json('{"a": 1}'), {"a": 1})
        self.assertIsNone(extract_json("not json"))


class TestPlanRefreshAfterWrite(unittest.TestCase):
    """SlmBrain._after_write must rebuild day_plan from the scheduler, not from the stale object."""

    def setUp(self):
        set_debug_time(at("10:00"))
        self.addCleanup(set_debug_time, None)

    def test_after_write_refreshes_day_plan(self):
        """After a verb writes, tools.day_plan.spans reflects the DB state immediately."""
        from unittest.mock import patch
        from thirties_core.brains.slm.pipeline import TurnResult
        from thirties_core.models import EventSpan, SpanCategory
        from datetime import datetime
        from zoneinfo import ZoneInfo

        sched = make_scheduler()
        plan, pending = sched.build_day_plan(DAY)
        from thirties_core.plan_tools import PlanTools
        tools = PlanTools(plan, pending, sched)
        brain = SlmBrain(tools, runtime=FakePipelineRuntime())

        spans_before = list(tools.day_plan.spans)

        # Simulate a verb writing a new span to the DB then calling on_change
        tz = ZoneInfo("UTC")
        new_span = EventSpan(
            id="p:new-span-test",
            title="Bench check",
            start_dt=datetime(DAY.year, DAY.month, DAY.day, 15, 0, tzinfo=tz),
            end_dt=datetime(DAY.year, DAY.month, DAY.day, 15, 30, tzinfo=tz),
            category=SpanCategory.TASK,
            is_firm=False,
        )
        sched.state_db.upsert_span(new_span)

        # _after_write should re-read from the DB
        brain._after_write()

        ids_after = {s.id for s in tools.day_plan.spans}
        self.assertIn("p:new-span-test", ids_after,
                      "day_plan.spans must include the new span after _after_write()")

    def test_respond_triggers_plan_refresh_via_on_change(self):
        """When run_turn invokes on_change, tools.day_plan is updated before respond() returns."""
        from unittest.mock import patch
        from thirties_core.brains.slm.pipeline import TurnResult
        from thirties_core.models import EventSpan, SpanCategory
        from datetime import datetime
        from zoneinfo import ZoneInfo

        sched = make_scheduler()
        plan, pending = sched.build_day_plan(DAY)
        from thirties_core.plan_tools import PlanTools
        tools = PlanTools(plan, pending, sched)
        brain = SlmBrain(tools, runtime=FakePipelineRuntime())

        tz = ZoneInfo("UTC")
        new_span = EventSpan(
            id="p:respond-test",
            title="Podcast listening",
            start_dt=datetime(DAY.year, DAY.month, DAY.day, 16, 0, tzinfo=tz),
            end_dt=datetime(DAY.year, DAY.month, DAY.day, 17, 0, tzinfo=tz),
            category=SpanCategory.TASK,
            is_firm=False,
        )

        def fake_run_turn(rt, sessions, ctx, text, verb_ctx):
            # Write a span to DB and call on_change, as a real verb would
            sched.state_db.upsert_span(new_span)
            verb_ctx.on_change()
            return TurnResult(reply="Added Podcast listening at 16:00.")

        # run_turn is imported inside respond() at call time, so patching the pipeline
        # module's attribute is what the from-import picks up.
        with patch("thirties_core.brains.slm.pipeline.run_turn", side_effect=fake_run_turn):
            reply = brain.respond("Add Podcast listening at 4 PM.")

        ids_after = {s.id for s in tools.day_plan.spans}
        self.assertIn("p:respond-test", ids_after,
                      "day_plan.spans must include the new span after respond() returns")
        self.assertIn("Podcast", reply)


class TestParsingHelpers(unittest.TestCase):

    def test_extract_json_bare(self):
        self.assertEqual(extract_json('{"x": 2}'), {"x": 2})

    def test_extract_json_fenced(self):
        self.assertEqual(extract_json('```json\n{"y": 3}\n```'), {"y": 3})

    def test_extract_json_prose(self):
        self.assertEqual(extract_json('Here: {"z": 4} done'), {"z": 4})

    def test_extract_json_none(self):
        self.assertIsNone(extract_json("nothing here"))
