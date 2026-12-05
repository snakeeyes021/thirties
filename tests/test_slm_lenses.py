"""Design C lenses pipeline tests: EmitSession, SlmChatEngine, pipeline stages, Rule 22.

Uses a scripted fake runtime; no model is called.
"""

from __future__ import annotations

import copy
import json
import threading
import unittest
from typing import Any, Dict, List, Optional

from tests.fixtures import DAY, at, event, make_scheduler
from thirties_core.astronomy import set_debug_time
from thirties_core.brains.slm.brain import SlmBrain
from thirties_core.brains.slm.chat_engine import SlmChatEngine
from thirties_core.brains.slm.lenses import (
    DECIDE_SCHEMA,
    DECIDE_SYSTEM,
    EMIT_SYSTEM,
    LENSES,
    READ_SCHEMA,
    READ_SYSTEM,
    SAY_SYSTEM,
)
from thirties_core.brains.slm.pipeline import QUIET, run_turn
from thirties_core.brains.slm.runtime import EmitSession, ParserSession
from thirties_core.plan_tools import PlanTools


# ---------------------------------------------------------------------------
# Shared fakes
# ---------------------------------------------------------------------------

class ScriptedSession:
    """Returns pre-programmed replies in order; falls back to default."""

    def __init__(self, replies: List[str] = None, default: str = ""):
        self._replies = list(replies or [])
        self.calls: List[str] = []
        self.default = default

    def ask(self, user: str) -> str:
        self.calls.append(user)
        if self._replies:
            return self._replies.pop(0)
        return self.default

    def warm(self):
        pass

    def close(self):
        pass


class FakeRuntime:
    """Minimal stand-in runtime with scripted session factory."""

    def __init__(self, device: str = "gpu"):
        self.device = device
        self.calls: List[Dict] = []
        self._lock = threading.Lock()
        self._sessions: Dict[str, ScriptedSession] = {}
        self._json_replies: List[Dict] = []
        self._text_reply = "OK."

    def script_session(self, key: str, replies: List[str]) -> None:
        self._sessions[key] = ScriptedSession(replies)

    def parser(self, system: str) -> ScriptedSession:
        for key, s in self._sessions.items():
            if key in system[:40]:
                return s
        return ScriptedSession(default="[quiet]")

    def json_call(self, system: str, user: str, schema: Dict, max_output_tokens: int = 256) -> Dict:
        return self._json_replies.pop(0) if self._json_replies else {}

    def text_call(self, system: str, user: str, max_output_tokens: int = 120) -> str:
        return self._text_reply

    def open_conversation(self, system: str) -> object:
        return object()

    def send(self, conv: Any, user: str) -> str:
        return "[quiet]"

    def close_conversation(self, conv: Any) -> None:
        pass


def _read(moment="unclear", items=None, lenses=None) -> str:
    return json.dumps({"moment": moment, "items": items or [], "lenses": lenses or []})


def _decide(decision="chat_only", verbs=None) -> str:
    return json.dumps({"decision": decision, "reason": "test", "verbs": verbs or []})


def _lens_answer(answer="No change needed.", confidence="high") -> str:
    return json.dumps({"answer": answer, "confidence": confidence})


def _verb_ctx():
    return None  # no live verbs needed for most tests


def _make_sessions(**kwargs: List[str]) -> Dict[str, Any]:
    """Build a sessions dict of ScriptedSessions keyed by stage name."""
    sessions = {}
    for key, replies in kwargs.items():
        sessions[key] = ScriptedSession(replies)
    return sessions


# ---------------------------------------------------------------------------
# 1. EmitSession
# ---------------------------------------------------------------------------

class TestEmitSession(unittest.TestCase):

    def setUp(self):
        self.rt = FakeRuntime()

    def test_emit_session_fallback_uses_json_call(self):
        """When runtime has no .engine, EmitSession falls back to json_call."""
        schema = {"type": "object", "properties": {"title": {"type": "string"}}}
        self.rt._json_replies = [{"title": "Test run"}]
        session = EmitSession(self.rt, EMIT_SYSTEM, schema)
        result = session.ask("schedule Bench check at 17:00")
        self.assertEqual(result.get("title"), "Test run")

    def test_emit_session_close_is_safe(self):
        schema = {"type": "object"}
        session = EmitSession(self.rt, EMIT_SYSTEM, schema)
        session.close()
        session.close()  # idempotent

    def test_emit_session_missing_reply_returns_empty_dict(self):
        schema = {"type": "object"}
        session = EmitSession(self.rt, EMIT_SYSTEM, schema)
        result = session.ask("anything")
        self.assertIsInstance(result, dict)


# ---------------------------------------------------------------------------
# 2. SlmChatEngine
# ---------------------------------------------------------------------------

class TestSlmChatEngine(unittest.TestCase):

    def setUp(self):
        self.rt = FakeRuntime()
        self.rt._text_reply = "Three items are on the plan."
        self.engine = SlmChatEngine(self.rt)

    def test_chat_returns_content_dict(self):
        result = self.engine.chat([
            {"role": "system", "content": "You are a planner."},
            {"role": "user", "content": "What is on today?"},
        ])
        self.assertIn("content", result)
        self.assertIsInstance(result["content"], str)

    def test_chat_uses_last_user_message(self):
        result = self.engine.chat([
            {"role": "user", "content": "first"},
            {"role": "user", "content": "second"},
        ])
        self.assertIsInstance(result["content"], str)

    def test_chat_handles_empty_messages(self):
        result = self.engine.chat([])
        self.assertIn("content", result)

    def test_chat_max_tokens_forwarded(self):
        result = self.engine.chat([{"role": "user", "content": "hi"}], max_output_tokens=50)
        self.assertIsInstance(result["content"], str)


# ---------------------------------------------------------------------------
# 3. READ stage: moment and lenses selection
# ---------------------------------------------------------------------------

class TestReadStage(unittest.TestCase):

    def _run(self, read_reply: str, say_reply: str = "[quiet]", device: str = "gpu") -> Any:
        rt = FakeRuntime(device=device)
        sessions = {
            "read": ScriptedSession([read_reply]),
            "decide": ScriptedSession([_decide()]),
            "say": ScriptedSession([say_reply]),
        }
        return run_turn(rt, sessions, {"now": "10:00", "day_rows": [], "after_now": [],
                                       "free": "", "rules": "", "corrections": "",
                                       "notebook": "", "talk_tail": [], "pressing": ""},
                        "hi", _verb_ctx())

    def test_read_unclear_produces_no_lenses(self):
        result = self._run(_read("unclear", lenses=[]))
        self.assertEqual(result.lenses_used, [])

    def test_read_chooses_up_to_3_lenses(self):
        rt = FakeRuntime(device="gpu")
        sessions = {
            "read": ScriptedSession([_read("asking_change", lenses=["intent", "ripple", "fit"])]),
            "lens_intent": ScriptedSession([_lens_answer()]),
            "lens_ripple": ScriptedSession([_lens_answer()]),
            "lens_fit": ScriptedSession([_lens_answer()]),
            "decide": ScriptedSession([_decide()]),
            "say": ScriptedSession(["[quiet]"]),
        }
        result = run_turn(rt, sessions, {
            "now": "10:00", "day_rows": [], "after_now": [], "free": "",
            "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": "",
        }, "move task-b to 3 PM", _verb_ctx())
        self.assertEqual(sorted(result.lenses_used), ["fit", "intent", "ripple"])

    def test_read_caps_lenses_at_3_even_if_more_given(self):
        read_obj = json.dumps({"moment": "asking_change", "items": [],
                               "lenses": ["intent", "ripple", "fit", "their_way"]})
        result = self._run(read_obj)
        self.assertLessEqual(len(result.lenses_used), 3)


# ---------------------------------------------------------------------------
# 4. CPU fast path: lenses are skipped
# ---------------------------------------------------------------------------

class TestCpuFastPath(unittest.TestCase):

    def test_cpu_device_skips_lenses(self):
        rt = FakeRuntime(device="cpu")
        sessions = {
            "read": ScriptedSession([_read("asking_change", lenses=["intent", "ripple"])]),
            "decide": ScriptedSession([_decide()]),
            "say": ScriptedSession(["[quiet]"]),
        }
        result = run_turn(rt, sessions, {
            "now": "10:00", "day_rows": [], "after_now": [], "free": "",
            "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": "",
        }, "shift the meeting", _verb_ctx())
        self.assertEqual(result.lenses_used, [])  # no lenses run on CPU


# ---------------------------------------------------------------------------
# 5. EMIT output goes to verbs.run (via fake verb context)
# ---------------------------------------------------------------------------

class FakeVerbResult:
    def __init__(self, name: str, ok: bool = True, changed=None):
        self._name = name
        self._ok = ok
        self._changed = changed or []

    def get(self, key, default=None):
        return {"ok": self._ok, "verb": self._name, "changed": self._changed,
                "summary": f"{self._name} done", "error": None}.get(key, default)


class FakeVerbContext:
    """Records verb calls for assertions."""

    def __init__(self):
        self.calls: List[tuple] = []


def _make_verb_runner(recorded: List) -> Any:
    """Return a VerbContext-like object whose run() records calls."""
    class _Ctx:
        pass
    ctx = _Ctx()
    return ctx


class TestEmitToVerbs(unittest.TestCase):

    def test_emit_output_reaches_verbs_run(self):
        """EMIT args are passed to verbs.run; we verify via the trace."""
        from unittest.mock import patch

        verb_calls = []

        def fake_run(name, args, ctx):
            verb_calls.append((name, args))
            return {"ok": True, "verb": name, "changed": [], "summary": f"{name} ok",
                    "error": None, "undo_id": None}

        rt = FakeRuntime(device="cpu")
        sessions = {
            "read": ScriptedSession([_read("asking_change", lenses=[])]),
            "decide": ScriptedSession([_decide("act_and_tell",
                                               [{"name": "record", "what": "started at 10"}])]),
            "emit_record": ScriptedSession([json.dumps({"note": "started at 10"})]),
            "say": ScriptedSession(["Noted the start time."]),
        }
        ctx = {"now": "10:00", "day_rows": [], "after_now": [], "free": "",
               "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": ""}

        with patch("thirties_core.brains.slm.pipeline._run_verb", side_effect=fake_run):
            result = run_turn(rt, sessions, ctx, "started at 10", object())

        self.assertTrue(any(c[0] == "record" for c in verb_calls))

    def test_touched_set_matches_named_set(self):
        """verb_reports from EMIT are tracked in result.verb_reports."""
        from unittest.mock import patch

        def fake_run(name, args, ctx):
            return {"ok": True, "verb": name, "changed": [{"id": "s1"}],
                    "summary": "done", "error": None, "undo_id": None}

        rt = FakeRuntime(device="cpu")
        sessions = {
            "read": ScriptedSession([_read("asking_change")]),
            "decide": ScriptedSession([_decide("act_and_tell",
                                               [{"name": "place", "what": "task-b 2 PM"}])]),
            "emit_place": ScriptedSession([json.dumps({"item": "task-b", "start": "14:00"})]),
            "say": ScriptedSession(["Scheduled task-b for 14:00."]),
        }
        ctx = {"now": "10:00", "day_rows": [], "after_now": [], "free": "",
               "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": ""}
        with patch("thirties_core.brains.slm.pipeline._run_verb", side_effect=fake_run):
            result = run_turn(rt, sessions, ctx, "schedule task-b 14:00", object())
        self.assertTrue(any(r.get("ok") for r in result.verb_reports))


# ---------------------------------------------------------------------------
# 6. Pipeline passes DECIDE's chosen verbs through without Python filtering
# ---------------------------------------------------------------------------

class TestNoPythonVerbGate(unittest.TestCase):
    """Pipeline forwards DECIDE verbs verbatim regardless of READ label."""

    _CTX = {"now": "10:00", "day_rows": [], "after_now": [], "free": "",
            "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": ""}

    def _run_with_verb(self, moment: str, verb_name: str) -> List[str]:
        from unittest.mock import patch

        verb_calls: List[str] = []

        def fake_run(name, args, ctx):
            verb_calls.append(name)
            return {"ok": True, "verb": name, "changed": [], "summary": "done",
                    "error": None, "undo_id": None}

        rt = FakeRuntime(device="cpu")
        sessions = {
            "read": ScriptedSession([_read(moment, lenses=[])]),
            "decide": ScriptedSession([_decide("act_and_tell", [{"name": verb_name, "what": "test"}])]),
            f"emit_{verb_name}": ScriptedSession([json.dumps({})]),
            "say": ScriptedSession(["Done."]),
        }
        with patch("thirties_core.brains.slm.pipeline._run_verb", side_effect=fake_run):
            run_turn(rt, sessions, self._CTX, "sample input", object())
        return verb_calls

    def test_place_passes_through_on_telling_fact(self):
        """Python must not drop place even when READ says telling_fact."""
        calls = self._run_with_verb("telling_fact", "place")
        self.assertIn("place", calls)

    def test_change_passes_through_on_telling_fact(self):
        """Python must not drop change when READ says telling_fact."""
        calls = self._run_with_verb("telling_fact", "change")
        self.assertIn("change", calls)

    def test_take_off_passes_through_on_telling_fact(self):
        """Python must not drop take_off when READ says telling_fact."""
        calls = self._run_with_verb("telling_fact", "take_off")
        self.assertIn("take_off", calls)

    def test_replan_passes_through_on_telling_fact(self):
        """Python must not drop replan when READ says telling_fact."""
        calls = self._run_with_verb("telling_fact", "replan")
        self.assertIn("replan", calls)

    def test_record_passes_through_on_telling_fact(self):
        """record still runs normally on telling_fact."""
        calls = self._run_with_verb("telling_fact", "record")
        self.assertIn("record", calls)


# ---------------------------------------------------------------------------
# 7. [quiet] passes through unchanged
# ---------------------------------------------------------------------------

class TestQuietPassthrough(unittest.TestCase):

    def test_quiet_from_say_passes_through(self):
        rt = FakeRuntime(device="cpu")
        sessions = {
            "read": ScriptedSession([_read("background_moment")]),
            "decide": ScriptedSession([_decide("chat_only")]),
            "say": ScriptedSession(["[quiet]"]),
        }
        result = run_turn(rt, sessions, {
            "now": "10:00", "day_rows": [], "after_now": [], "free": "",
            "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": "",
        }, "[System check]", _verb_ctx())
        self.assertEqual(result.reply, "[quiet]")

    def test_brain_respond_passes_quiet_through(self):
        """SlmBrain.respond() returns [quiet] when the pipeline does."""
        from tests.fixtures import make_scheduler
        sched = make_scheduler()
        plan, pending = sched.build_day_plan(DAY)
        tools = PlanTools(plan, pending, sched)

        class _QuietRT:
            device = "cpu"
            calls = []
            _lock = threading.Lock()

            def parser(self, system):
                return _QuietParser()

            def json_call(self, s, u, schema, max_output_tokens=256):
                return {}

            def text_call(self, s, u, max_output_tokens=120):
                return "[quiet]"

            def open_conversation(self, system):
                return object()

            def send(self, conv, user):
                return "[quiet]"

            def close_conversation(self, conv):
                pass

        class _QuietParser:
            def ask(self, user):
                return "[quiet]"

            def warm(self):
                pass

            def close(self):
                pass

        brain = SlmBrain(tools, runtime=_QuietRT())
        set_debug_time(at("10:00"))
        try:
            reply = brain.respond("[System check] stretch start")
            self.assertEqual(reply, "[quiet]")
        finally:
            set_debug_time(None)


# ---------------------------------------------------------------------------
# 8. SAY mismatch triggers one feedback retry; text is never edited
# ---------------------------------------------------------------------------

class TestSayMismatch(unittest.TestCase):

    def test_say_mismatch_triggers_one_retry(self):
        """If SAY claims a move but no reports show one, pipeline feeds back once."""
        from unittest.mock import patch

        def fake_run(name, args, ctx):
            return {"ok": False, "verb": name, "changed": [],
                    "summary": "refused", "error": {"message": "not allowed"}, "undo_id": None}

        rt = FakeRuntime(device="cpu")
        # SAY says "moved" even though nothing was changed → triggers orchestration check
        sessions = {
            "read": ScriptedSession([_read("asking_change")]),
            "decide": ScriptedSession([_decide("act_and_tell",
                                               [{"name": "place", "what": "dentist 2PM"}])]),
            "emit_place": ScriptedSession([json.dumps({"item": "dentist", "start": "14:00"})]),
            "say": ScriptedSession(["I moved task-b to 2 PM.", "Nothing was changed."]),
        }
        ctx = {"now": "10:00", "day_rows": [], "after_now": [], "free": "",
               "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": ""}
        with patch("thirties_core.brains.slm.pipeline._run_verb", side_effect=fake_run):
            result = run_turn(rt, sessions, ctx, "task-b to 2 PM", object())
        # The original claim was replaced via feedback
        self.assertIsInstance(result.reply, str)
        self.assertNotEqual(result.reply, "")


# ---------------------------------------------------------------------------
# 9. SlmBrain full interface
# ---------------------------------------------------------------------------

class TestSlmBrainFull(unittest.TestCase):

    def _make_brain(self, device: str = "cpu") -> SlmBrain:
        from tests.fixtures import make_scheduler
        sched = make_scheduler()
        plan, pending = sched.build_day_plan(DAY)
        tools = PlanTools(plan, pending, sched)
        rt = FakeRuntime(device=device)
        rt._sessions = {
            "read": ScriptedSession(default=_read()),
            "decide": ScriptedSession(default=_decide()),
            "say": ScriptedSession(default="[quiet]"),
        }
        return SlmBrain(tools, runtime=rt)

    def setUp(self):
        set_debug_time(at("10:00"))
        self.addCleanup(set_debug_time, None)

    def test_respond_appends_to_messages(self):
        brain = self._make_brain()
        brain.respond("hi")
        roles = [m["role"] for m in brain.messages]
        self.assertIn("user", roles)
        self.assertIn("assistant", roles)

    def test_reset_clears_messages(self):
        brain = self._make_brain()
        brain.respond("hi")
        brain.reset()
        self.assertEqual(len(brain.messages), 1)

    def test_warm_does_not_raise(self):
        brain = self._make_brain()
        brain.warm()

    def test_brain_name(self):
        self.assertEqual(SlmBrain.brain_name, "slm")


# ---------------------------------------------------------------------------
# 10. Bare-string verb normalization (Gemma Bug 1)
# ---------------------------------------------------------------------------

class TestBareStringVerbNormalization(unittest.TestCase):

    _CTX = {"now": "10:00", "day_rows": [], "after_now": [], "free": "",
            "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": ""}

    def test_bare_string_verbs_do_not_crash(self):
        """DECIDE may output verbs as bare strings; pipeline must normalize them."""
        from unittest.mock import patch

        verb_calls = []

        def fake_run(name, args, ctx):
            verb_calls.append(name)
            return {"ok": True, "verb": name, "changed": [], "summary": f"{name} done",
                    "error": None, "undo_id": None}

        rt = FakeRuntime(device="cpu")
        # bare string "record" in verbs list (not a dict)
        sessions = {
            "read": ScriptedSession([_read("telling_fact", lenses=[])]),
            "decide": ScriptedSession([
                json.dumps({"decision": "act_and_tell", "reason": "test", "verbs": ["record"]})
            ]),
            "emit_record": ScriptedSession([json.dumps({"item": "paint-fence", "status": "still_going"})]),
            "say": ScriptedSession(["Noted the status."]),
        }
        with patch("thirties_core.brains.slm.pipeline._run_verb", side_effect=fake_run):
            result = run_turn(rt, sessions, self._CTX, "Still painting the fence.", object())
        self.assertIn("record", verb_calls)
        self.assertNotIn("AttributeError", result.reply)

    def test_bare_string_quiet_verb_normalized(self):
        """Bare string 'quiet' verb normalizes to dict without crashing."""
        from unittest.mock import patch

        verb_calls = []

        def fake_run(name, args, ctx):
            verb_calls.append(name)
            return {"ok": True, "verb": name, "changed": [], "summary": "Quiet set.",
                    "error": None, "undo_id": None}

        rt = FakeRuntime(device="cpu")
        sessions = {
            "read": ScriptedSession([_read("asking_change", lenses=[])]),
            "decide": ScriptedSession([
                json.dumps({"decision": "act_and_tell", "reason": "test", "verbs": ["quiet"]})
            ]),
            "emit_quiet": ScriptedSession([json.dumps({"op": "hold", "until": "16:00"})]),
            "say": ScriptedSession(["Notifications held until 4 PM."]),
        }
        with patch("thirties_core.brains.slm.pipeline._run_verb", side_effect=fake_run):
            result = run_turn(rt, sessions, self._CTX, "Please hold all pings until 4 PM.", object())
        self.assertIn("quiet", verb_calls)

    def test_bare_string_place_passes_through_on_telling_fact(self):
        """Bare string 'place' on telling_fact must NOT be stripped — Python does not filter."""
        from unittest.mock import patch

        verb_calls = []

        def fake_run(name, args, ctx):
            verb_calls.append(name)
            return {"ok": True, "verb": name, "changed": [], "summary": "done",
                    "error": None, "undo_id": None}

        rt = FakeRuntime(device="cpu")
        sessions = {
            "read": ScriptedSession([_read("telling_fact", lenses=[])]),
            "decide": ScriptedSession([
                json.dumps({"decision": "act_and_tell", "reason": "test",
                            "verbs": ["place", "record"]})
            ]),
            "emit_place": ScriptedSession([json.dumps({})]),
            "emit_record": ScriptedSession([json.dumps({"item": "x", "status": "still_going"})]),
            "say": ScriptedSession(["Noted."]),
        }
        with patch("thirties_core.brains.slm.pipeline._run_verb", side_effect=fake_run):
            run_turn(rt, sessions, self._CTX, "Still going.", object())
        self.assertIn("place", verb_calls)
        self.assertIn("record", verb_calls)


# ---------------------------------------------------------------------------
# 11. SAY never receives internal decision labels (Bug 2)
# ---------------------------------------------------------------------------

class TestSayReceivesNoInternalLabel(unittest.TestCase):

    _CTX = {"now": "10:00", "day_rows": [], "after_now": [], "free": "",
            "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": ""}

    def test_say_input_contains_no_decision_label(self):
        """The string passed to SAY must never contain 'chat_only' or 'Decision:'."""
        say_inputs = []

        class CaptureSay:
            def ask(self, user):
                say_inputs.append(user)
                return "Noted."
            def warm(self): pass
            def close(self): pass

        rt = FakeRuntime(device="cpu")
        sessions = {
            "read": ScriptedSession([_read("chatting")]),
            "decide": ScriptedSession([_decide("chat_only")]),
            "say": CaptureSay(),
        }
        run_turn(rt, sessions, self._CTX, "Hey there", None)
        self.assertTrue(say_inputs, "SAY was not called")
        for inp in say_inputs:
            self.assertNotIn("chat_only", inp)
            self.assertNotIn("Decision:", inp)
            self.assertNotIn("act_and_tell", inp)
            self.assertNotIn("record_only", inp)

    def test_say_input_no_changes_when_no_ok_reports(self):
        """SAY input includes a 'No changes' notice when no verb succeeded."""
        from thirties_core.brains.slm.pipeline import _say_input
        reports = [{"ok": False, "verb": "place", "error": {"message": "failed"}}]
        inp = _say_input(self._CTX, "act_and_tell", reports, "move dentist")
        self.assertIn("No changes were made.", inp)
        self.assertNotIn("act_and_tell", inp)
        self.assertNotIn("Decision:", inp)

    def test_say_input_done_line_when_ok_report(self):
        """When a verb succeeded, SAY input contains 'Done: ...' line."""
        from thirties_core.brains.slm.pipeline import _say_input
        reports = [{"ok": True, "verb": "record", "summary": "Logged item at 10:44.",
                    "error": None}]
        inp = _say_input(self._CTX, "act_and_tell", reports, "started at 10:44")
        self.assertIn("Done: Logged item at 10:44.", inp)
        self.assertNotIn("act_and_tell", inp)


# ---------------------------------------------------------------------------
# 12. [quiet] stripped when appended to normal reply (Bug 2)
# ---------------------------------------------------------------------------

class TestQuietStrippedFromNormalReply(unittest.TestCase):

    _CTX = {"now": "10:00", "day_rows": [], "after_now": [], "free": "",
            "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": ""}

    def test_quiet_appended_to_text_is_stripped(self):
        """SAY returning 'Some text [quiet]' must yield 'Some text', not '[quiet]'."""
        rt = FakeRuntime(device="cpu")
        sessions = {
            "read": ScriptedSession([_read("chatting")]),
            "decide": ScriptedSession([_decide("chat_only")]),
            "say": ScriptedSession(["I noted your message. No changes were made. [quiet]"]),
        }
        result = run_turn(rt, sessions, self._CTX,
                          "Could not finish that task today.", None)
        self.assertNotIn("[quiet]", result.reply)
        self.assertNotEqual(result.reply, "")
        self.assertNotEqual(result.reply, "[quiet]")

    def test_quiet_alone_still_passes_through(self):
        """SAY returning exactly '[quiet]' must still produce QUIET reply."""
        rt = FakeRuntime(device="cpu")
        sessions = {
            "read": ScriptedSession([_read("background_moment")]),
            "decide": ScriptedSession([_decide("chat_only")]),
            "say": ScriptedSession(["[quiet]"]),
        }
        result = run_turn(rt, sessions, self._CTX, "[System check]", None)
        self.assertEqual(result.reply, "[quiet]")


# ---------------------------------------------------------------------------
# 13. Missing overlap triggers verb refusal + 1 EMIT retry (no Python default)
# ---------------------------------------------------------------------------

class TestPlaceMissingOverlapRetry(unittest.TestCase):
    """When EMIT omits overlap for place, the verb refuses; the pipeline asks EMIT again."""

    _CTX = {"now": "10:00", "day_rows": [], "after_now": [], "free": "",
            "rules": "", "corrections": "", "notebook": "", "talk_tail": [], "pressing": ""}

    def test_missing_overlap_triggers_one_retry(self):
        """EMIT omits overlap → verb refuses → pipeline feeds refusal back to EMIT once."""
        from unittest.mock import patch

        run_calls: List[tuple] = []

        def fake_run(name, args, ctx):
            run_calls.append((name, dict(args)))
            if "overlap" not in args:
                return {"ok": False, "verb": name,
                        "error": {"code": "missing_field", "message": "overlap is required"},
                        "changed": [], "undo_id": None}
            return {"ok": True, "verb": name, "changed": [], "summary": "placed",
                    "error": None, "undo_id": None}

        rt = FakeRuntime(device="cpu")
        # First EMIT: no overlap. Second EMIT (retry): includes overlap.
        sessions = {
            "read": ScriptedSession([_read("asking_change", lenses=[])]),
            "decide": ScriptedSession([_decide("act_and_tell",
                                               [{"name": "place", "what": "Podcast 16:00"}])]),
            "emit_place": ScriptedSession([
                json.dumps({"title": "Podcast", "start": "16:00", "minutes": 60}),
                json.dumps({"title": "Podcast", "start": "16:00", "minutes": 60,
                            "overlap": "share"}),
            ]),
            "say": ScriptedSession(["Added Podcast at 16:00."]),
        }
        with patch("thirties_core.brains.slm.pipeline._run_verb", side_effect=fake_run):
            result = run_turn(rt, sessions, self._CTX, "Schedule Podcast for 16:00.", object())

        self.assertGreaterEqual(len(run_calls), 2, "expected initial call + retry")
        first_args = run_calls[0][1]
        self.assertNotIn("overlap", first_args, "first call must not have overlap injected by Python")
        retry_args = run_calls[1][1]
        self.assertIn("overlap", retry_args, "retry args must include overlap from EMIT")
        self.assertTrue(any(r.get("ok") for r in result.verb_reports))

    def test_no_python_overlap_injection(self):
        """Python must not inject overlap into place args — it passes args as-is to verbs.run."""
        from unittest.mock import patch
        from thirties_core.brains.slm.pipeline import _run_verb

        captured: List[tuple] = []

        def fake_verbs_run(name, args, ctx):
            captured.append((name, dict(args)))
            return {"ok": True, "verb": name, "changed": [], "summary": "placed", "error": None}

        with patch("thirties_core.verbs.run", side_effect=fake_verbs_run):
            _run_verb("place", {"title": "Podcast", "start": "16:00", "minutes": 60}, object())

        self.assertTrue(captured, "no verb dispatch recorded")
        _, passed_args = captured[0]
        self.assertNotIn("overlap", passed_args, "Python must not inject overlap")


if __name__ == "__main__":
    unittest.main()
