"""Agent mode (thirties_core/agent_mode/): the developer switch that hands each turn to a full Gemini run.

No model and no agy is ever run here: the agy call is a stand-in runner, and the quota readings are given.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests.fixtures import DAY, FakeJoplinAPI, at, event, make_scheduler, temp_dir
from thirties_core import agent_mode
from thirties_core.agent_mode import guard, route
from thirties_core.agent_mode.bridge import ToolBridge
from thirties_core.agent_mode.session import (AGENT_DIR_ENV, AGY_DIR, DEFAULT_EFFORT, DEFAULT_MODEL, WORKSPACE_NAME,
                                              AgentSession, TurnResult, agent_dir, build_command, model_name,
                                              mcp_schema_dir, prepare_workspace, read_output)
from thirties_core.inference import split_thinking_level
from thirties_core.agent_mode.tools import AgentTools, Journal
from thirties_core.agent_mode import tools_server
from thirties_core.astronomy import set_debug_time
from thirties_core.conversation import ConversationManager
from thirties_core.inference import MockInferenceEngine
from thirties_core.lists import ROLES, ListCatalog
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.settings import Settings

REPO = Path(__file__).resolve().parent.parent

KILN = ("# Glaze bench\n"
        "- [ ] Mix the celadon batch\n"
        "    - [ ] Sieve it twice\n"
        "- [x] Label the shelf bins\n"
        "## Firing\n"
        "- [ ] Load the bisque kiln\n")
COOP = "- [ ] Return the spoke wrench\n- [ ] Patch the demo tube\n"
OPENING = "- [x] Unlock the tool wall\n- [x] Switch on the dust extractor\n"


def agy_stream(response: str, conversation_id: str = "conv-7f3", status: str = "SUCCESS") -> str:
    """What agy prints in stream-json mode, as its docs describe it."""
    return "\n".join(json.dumps(e) for e in (
        {"event": "init", "conversation_id": conversation_id, "init": {"cwd": "/x", "tools": []}},
        {"event": "step_update", "step_update": {"conversation_id": conversation_id, "step_index": 0,
                                                 "state": "DONE", "step_type": "agent_response"}},
        {"event": "result", "result": {"conversation_id": conversation_id, "status": status,
                                       "response": response, "num_turns": 1}},
    )) + "\n"


class AgentModeCase(unittest.TestCase):
    """A person's lists in a stand-in Joplin, their day in a temp state database, and a temp workspace for Gemini."""

    def setUp(self) -> None:
        set_debug_time(at("11:10"))
        self.addCleanup(set_debug_time, None)
        self.ws = Path(temp_dir("thirties_agent_ws_")) / "workspace"
        env = patch.dict(os.environ, {AGENT_DIR_ENV: str(self.ws)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(agent_mode.AGENT_MODE_ENV, None)
        ledger = patch("thirties_core.inference.AGY_LEDGER", Path(temp_dir("thirties_agent_ledger_")) / "calls.log")
        self.ledger = ledger.start()
        self.addCleanup(ledger.stop)
        self.sched = make_scheduler([event("ev1", "14:35", "15:25", "Kiln vendor call")])
        self.sched.config.joplin.write_back, self.sched.config.joplin.api_token = True, "tok"
        self.api = FakeJoplinAPI({
            "n_kiln": {"id": "n_kiln", "title": "Kiln Studio", "body": KILN},
            "n_coop": {"id": "n_coop", "title": "Bike Co-op", "body": COOP},
            "n_open": {"id": "n_open", "title": "Workshop Opening", "body": OPENING},
        })
        self.joplin = MagicMock()
        self.joplin.api_client = self.api
        self.joplin.fetch_active_notes.side_effect = lambda: [
            {"id": nid, "title": n["title"], "source_notebook": "Projects", "body": n["body"]}
            for nid, n in self.api.notes.items()]
        ListCatalog(self.sched.state_db).set_role("n_open", "routine", "Workshop Opening")
        self.engine = MockInferenceEngine()

    def manager(self) -> ConversationManager:
        plan, pending = self.sched.build_day_plan(DAY)
        return ConversationManager(plan, [], pending, self.sched, joplin_engine=self.joplin,
                                   inference_engine=self.engine, active_notes=[])

    def tools(self) -> AgentTools:
        from thirties_core.joplin_writeback import JoplinWriter
        return AgentTools(self.sched, self.joplin, lambda: JoplinWriter(self.sched.config, self.sched.state_db,
                                                                        self.api),
                          Journal(route.journal_path(agent_dir())), day=lambda: DAY)

    def call(self, tools: AgentTools, name: str, **args) -> dict:
        return json.loads(tools.call(name, args))


# --- the switch ---

class TestTheSwitch(AgentModeCase):

    def test_off_by_default(self):
        self.assertFalse(agent_mode.is_on(self.sched.config, self.sched.state_db))
        self.assertFalse(self.sched.config.assistant.agent_mode)

    def test_on_by_env_config_or_this_devices_setting(self):
        with patch.dict(os.environ, {agent_mode.AGENT_MODE_ENV: "1"}):
            self.assertTrue(agent_mode.is_on(self.sched.config, self.sched.state_db))
        self.sched.config.assistant.agent_mode = True
        self.assertTrue(agent_mode.is_on(self.sched.config, self.sched.state_db))
        Settings(self.sched.state_db).set(agent_mode.SETTING, False)  # the device's switch wins over config
        self.assertFalse(agent_mode.is_on(self.sched.config, self.sched.state_db))
        Settings(self.sched.state_db).set(agent_mode.SETTING, True)
        self.sched.config.assistant.agent_mode = False
        self.assertTrue(agent_mode.is_on(self.sched.config, self.sched.state_db))


# --- routing ---

class TestRouting(AgentModeCase):

    def setUp(self) -> None:
        super().setUp()
        self.runs = []
        go = patch.object(guard, "check", return_value=guard.Verdict(True))
        go.start()
        self.addCleanup(go.stop)

    def fake_run(self, reply="The bisque kiln is on your list for the 13:00 block."):
        def run(session, text, day):
            self.runs.append((text, day))
            return TurnResult(True, reply=reply, conversation_id="conv-1")
        return patch.object(AgentSession, "run", run)

    def test_off_the_usual_assistant_answers(self):
        self.engine.set_next_response({"role": "assistant", "content": "Usual reply.", "tool_calls": []})
        with self.fake_run(), patch.object(AgentSession, "agy_binary", return_value="/nonexistent/agy"):
            out = self.manager().send_user_message("what's on the glaze bench?")
        self.assertEqual(out, "Usual reply.")
        self.assertEqual(self.runs, [])

    def test_on_the_agent_answers_and_the_usual_assistant_is_never_asked(self):
        Settings(self.sched.state_db).set(agent_mode.SETTING, True)
        self.engine.chat = MagicMock(side_effect=AssertionError("the usual assistant was asked"))
        m = self.manager()
        with self.fake_run(), patch.object(AgentSession, "agy_binary", return_value="/nonexistent/agy"):
            out = m.send_user_message("what's on the glaze bench?")
        self.assertEqual(out, "The bisque kiln is on your list for the 13:00 block.")
        self.assertEqual(self.runs, [("what's on the glaze bench?", DAY)])
        shown = m.history()
        self.assertEqual([h["role"] for h in shown], ["user", "assistant"])
        self.assertEqual(shown[1]["content"], out)  # as Gemini wrote it: no checks on the reply
        self.assertEqual(self.manager().history()[-1]["content"], out)  # stored for the other clients

    def test_telegram_follows_the_same_route(self):
        Settings(self.sched.state_db).set(agent_mode.SETTING, True)
        self.engine.chat = MagicMock(side_effect=AssertionError("the usual assistant was asked"))
        with self.fake_run("Noted."), patch.object(AgentSession, "agy_binary", return_value="/nonexistent/agy"):
            out = self.manager().send_user_message("patch tube first", via="telegram")
        self.assertEqual(out, "Noted.")
        self.assertEqual(len(self.runs), 1)

    def test_turning_it_off_returns_to_the_usual_assistant(self):
        Settings(self.sched.state_db).set(agent_mode.SETTING, True)
        m = self.manager()
        with self.fake_run("Agent here."), patch.object(AgentSession, "agy_binary", return_value="/nonexistent/agy"):
            self.assertEqual(m.send_user_message("first"), "Agent here.")
            Settings(self.sched.state_db).set(agent_mode.SETTING, False)
            self.engine.set_next_response({"role": "assistant", "content": "Usual again.", "tool_calls": []})
            self.assertEqual(m.send_user_message("second"), "Usual again.")
        self.assertEqual(len(self.runs), 1)

    def test_a_failed_agent_run_hands_the_turn_over_and_says_so_once(self):
        Settings(self.sched.state_db).set(agent_mode.SETTING, True)
        failing = patch.object(AgentSession, "run", lambda s, t, d: TurnResult(False, error="agy failed"))
        m = self.manager()
        with failing, patch.object(AgentSession, "agy_binary", return_value="/nonexistent/agy"):
            self.engine.set_next_response({"role": "assistant", "content": "Usual reply.", "tool_calls": []})
            first = m.send_user_message("one")
            self.engine.set_next_response({"role": "assistant", "content": "Usual reply two.", "tool_calls": []})
            second = m.send_user_message("two")
        self.assertTrue(first.startswith(route.FAILED_LINE))
        self.assertEqual(second, "Usual reply two.")
        self.assertEqual(m.history()[-1]["content"], "Usual reply two.")
        self.assertTrue(any(h["content"].startswith(route.FAILED_LINE) for h in m.history()))

    def test_its_own_lines_name_no_clock_time(self):
        import re
        for line in (route.QUOTA_LINE, route.FAILED_LINE, route.CHANGED_LINE, route.EMPTY_REPLY):
            self.assertIsNone(re.search(r"\d:\d\d", line), line)

    def test_agent_undo_is_a_slash_command(self):
        tools = self.tools()
        self.call(tools, "tick_line", note="Bike Co-op", line=2)
        out = self.manager().send_user_message(agent_mode.UNDO_COMMAND)
        self.assertIn("Undone", out)
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)


# --- the guard ---

class TestTheGuard(AgentModeCase):

    def test_below_35_percent_hands_over(self):
        self.assertFalse(guard.check(five_hour=lambda: 0.34).go)
        self.assertTrue(guard.check(five_hour=lambda: 0.35).go)
        self.assertTrue(guard.check(five_hour=lambda: 0.8).go)

    def test_no_reading_lets_the_turn_run(self):
        self.assertTrue(guard.check(five_hour=lambda: None).go)
        self.assertTrue(guard.check().go)

    def test_a_reading_is_reused_for_a_few_minutes(self):
        guard._last.clear()
        asked = []
        with patch.object(guard, "five_hour_from_agy", lambda cmd, cwd: asked.append(1) or 0.6):
            read = guard.reading_from(["agy"], Path("."))
            self.assertEqual((read(), read()), (0.6, 0.6))
        self.assertEqual(len(asked), 1)
        guard._last.clear()

    def test_the_reading_from_agy(self):
        quota = {"command": {"data": {"groups": [
            {"name": "Gemini 4 Argon", "buckets": [{"window": "5h", "remaining_fraction": 0.9}]},
            {"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": 0.6},
                                                  {"window": "5h", "remaining_fraction": 0.22}]}]}}}
        self.assertAlmostEqual(guard.parse_agy_quota(json.dumps(quota)), 0.22)
        self.assertIsNone(guard.parse_agy_quota("not json"))

    def test_low_quota_turn_goes_to_the_usual_assistant_with_one_line(self):
        Settings(self.sched.state_db).set(agent_mode.SETTING, True)
        ran = []
        reading = patch.object(guard, "reading_from", return_value=lambda: 0.21)
        m = self.manager()
        with reading, patch.object(AgentSession, "run", lambda *a: ran.append(a)), \
                patch.object(AgentSession, "agy_binary", return_value="/nonexistent/agy"):
            self.engine.set_next_response({"role": "assistant", "content": "Usual reply.", "tool_calls": []})
            out = m.send_user_message("anything new on the co-op list?")
        self.assertEqual(ran, [])
        self.assertEqual(out, f"{route.QUOTA_LINE}\n\nUsual reply.")
        self.assertEqual(m.history()[-1]["content"], out)


# --- the workspace and the agy call ---

class TestWorkspace(AgentModeCase):

    def test_created_0700_outside_the_repository(self):
        ws = agent_dir()
        self.assertEqual(stat.S_IMODE(ws.stat().st_mode), 0o700)
        self.assertNotIn(str(REPO), str(ws.resolve()))
        os.chmod(ws, 0o755)  # loosened by hand: tightened again
        self.assertEqual(stat.S_IMODE(agent_dir().stat().st_mode), 0o700)

    def test_default_place_is_the_apps_data_folder(self):
        with patch.dict(os.environ, {AGENT_DIR_ENV: ""}), patch("pathlib.Path.home",
                                                                 return_value=Path(temp_dir("thirties_home_"))):
            ws = agent_dir()
        self.assertEqual(ws.parts[-4:], (".local", "share", "thirties", WORKSPACE_NAME))

    def test_brief_tool_server_and_permissions_are_written(self):
        ws = agent_dir()
        settings = prepare_workspace(ws)
        brief = (ws / "AGENTS.md").read_text()
        self.assertIn("half-hour blocks", brief)
        self.assertIn("state.md", brief)
        mcp = json.loads((ws / AGY_DIR / "mcp_config.json").read_text())["mcpServers"]["thirties"]
        self.assertEqual(mcp["args"][-1], str(ws / "tools.sock"))
        self.assertTrue((ws / "bin" / "tools_server.py").is_file())
        allow = json.loads(settings.read_text())["permissions"]["allow"]
        self.assertEqual(allow[0], "mcp(thirties/*)")
        self.assertEqual(allow[1], f"read_file({mcp_schema_dir()}/**)")
        self.assertIn(f"read_file({ws}/**)", allow)
        self.assertIn(f"write_file({ws}/**)", allow)
        self.assertIn(f"write_file({os.path.realpath(ws)}/**)", allow)
        self.assertFalse([a for a in allow if a.startswith("write_file(") and "/mcp/" in a], allow)
        self.assertTrue((ws / "state.md").is_file())  # there from the start: a first read finds it
        for f in (ws / "AGENTS.md", ws / AGY_DIR / "mcp_config.json", settings):
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)

    def test_the_agy_command(self):
        ws = agent_dir()
        model = model_name(DEFAULT_MODEL, DEFAULT_EFFORT)
        self.assertEqual(split_thinking_level(model), (DEFAULT_MODEL, "low"))
        self.assertEqual(model_name(model, "high"), model)  # a level already named stays
        cmd = build_command("/opt/agy", ws, ws / "agy-settings.json", model, "conv-9")
        self.assertEqual(cmd[0], "/opt/agy")
        self.assertNotIn("--mode", cmd)  # auto mode isn't available on every account; the allow rules do the work
        for flag, value in (("--model", model), ("--add-dir", str(ws)),
                            ("--settings", str(ws / "agy-settings.json")), ("--conversation", "conv-9"),
                            ("--output-format", "stream-json"), ("--input-format", "stream-json")):
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertNotIn("--conversation", build_command("/opt/agy", ws, ws / "s.json", "m", None))

    def test_a_turn_resumes_the_days_conversation_and_logs_the_call(self):
        calls = []

        def runner(cmd, **kw):
            calls.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, 0, stdout=agy_stream("Sure.", "conv-a1"), stderr="")
        session = AgentSession(runner=runner)
        with patch.object(AgentSession, "agy_binary", return_value="/opt/agy"):
            first = session.run("load the kiln after the vendor call", DAY)
            second = session.run("and the tube patch?", DAY)
        self.assertTrue(first.ok and second.ok)
        self.assertEqual(first.reply, "Sure.")
        self.assertNotIn("--conversation", calls[0][0])
        self.assertEqual(calls[1][0][calls[1][0].index("--conversation") + 1], "conv-a1")
        self.assertIn("personal assistant", json.loads(calls[0][1]["input"])["message"]["content"])  # its brief
        self.assertEqual(json.loads(calls[1][1]["input"])["message"]["content"], "and the tube patch?")
        self.assertEqual(calls[0][1]["cwd"], agent_dir())
        rows = self.ledger.read_text().splitlines()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].split("\t")[1:], [model_name(DEFAULT_MODEL), "ok", agent_mode.CALLER])

    def test_a_turn_with_no_reply_is_asked_once_more_in_the_same_conversation(self):
        outs = [subprocess.CompletedProcess([], 0, stdout=agy_stream("", "conv-c3"), stderr=""),
                subprocess.CompletedProcess([], 0, stdout=agy_stream("The bench list has two lines.", "conv-c3"),
                                            stderr="")]
        calls = []

        def runner(cmd, **kw):
            calls.append((cmd, kw))
            return outs.pop(0)
        session = AgentSession(runner=runner)
        with patch.object(AgentSession, "agy_binary", return_value="/opt/agy"):
            out = session.run("what's on the bench list?", DAY)
        self.assertEqual(out.reply, "The bench list has two lines.")
        self.assertEqual(calls[1][0][calls[1][0].index("--conversation") + 1], "conv-c3")
        self.assertIn("without a reply", json.loads(calls[1][1]["input"])["message"]["content"])

    def test_the_days_history_note_is_there_before_a_turn(self):
        session = AgentSession(runner=lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0, stdout=agy_stream("Hi.", "conv-d4"), stderr=""))
        with patch.object(AgentSession, "agy_binary", return_value="/opt/agy"):
            session.run("hi", DAY)
        self.assertTrue((agent_dir() / "history" / f"{DAY.isoformat()}.md").is_file())
        self.assertTrue((agent_dir() / "state.md").is_file())

    def test_a_lost_conversation_starts_a_new_one(self):
        outs = [subprocess.CompletedProcess([], 1, stdout="", stderr="conversation not found"),
                subprocess.CompletedProcess([], 0, stdout=agy_stream("Fresh.", "conv-b2"), stderr="")]
        session = AgentSession(runner=lambda cmd, **kw: outs.pop(0))
        session.conversations.set(DAY, "conv-gone")
        with patch.object(AgentSession, "agy_binary", return_value="/opt/agy"):
            out = session.run("hello", DAY)
        self.assertTrue(out.ok)
        self.assertEqual(session.conversations.get(DAY), "conv-b2")

    def test_reading_the_output(self):
        result, conv = read_output(agy_stream("Done that.", "conv-z"))
        self.assertEqual((result["response"], conv), ("Done that.", "conv-z"))
        self.assertEqual(read_output("garbage"), (None, ""))


# --- the tools ---

class TestIgnoredNotes(AgentModeCase):
    """Role ignore: never listed, read or changed in Agent mode (the usual path drops it too)."""

    def setUp(self) -> None:
        super().setUp()
        self.api.notes["n_shed"] = {"id": "n_shed", "title": "Shed log", "body": "- [x] Oiled the lathe bed\n"}
        ListCatalog(self.sched.state_db).set_role("n_shed", "ignore", "Shed log")

    def test_it_is_not_in_the_lists(self):
        out = self.call(self.tools(), "read_lists")
        self.assertNotIn("n_shed", [n["id"] for n in out["notes"]])
        self.assertNotIn("Oiled the lathe bed", json.dumps(out))

    def test_it_cannot_be_read_or_written_by_name(self):
        t = self.tools()
        self.assertIn("error", self.call(t, "read_lists", note="Shed log"))
        self.assertIn("error", self.call(t, "add_line", note="Shed log", text="Sharpen the gouges"))
        self.assertIn("error", self.call(t, "tick_line", note="n_shed", line=1))
        self.assertEqual(self.api.notes["n_shed"]["body"], "- [x] Oiled the lathe bed\n")  # untouched


class TestListTools(AgentModeCase):

    def test_read_lists_as_written(self):
        out = self.call(self.tools(), "read_lists")
        kiln = next(n for n in out["notes"] if n["id"] == "n_kiln")
        self.assertEqual(kiln["title"], "Kiln Studio")
        self.assertNotIn("role", kiln)  # nothing on record: no role given
        opening = next(n for n in out["notes"] if n["id"] == "n_open")
        self.assertEqual(opening["role"], "routine: " + ROLES["routine"])  # the app's own record
        self.assertEqual(kiln["lines"][:4], ["1: # Glaze bench", "2: - [ ] Mix the celadon batch",
                                             "3:     - [ ] Sieve it twice", "4: - [x] Label the shelf bins"])

    def test_tick_untick_edit_add_remove(self):
        t = self.tools()
        self.call(t, "tick_line", note="n_kiln", line=3, expect="Sieve it twice")
        self.assertIn("    - [x] Sieve it twice\n", self.api.notes["n_kiln"]["body"])
        self.call(t, "untick_line", note="Kiln Studio", line=4)
        self.assertIn("- [ ] Label the shelf bins\n", self.api.notes["n_kiln"]["body"])
        self.call(t, "edit_line", note="Kiln Studio", line=6, text="Load the glaze kiln")
        self.assertIn("- [ ] Load the glaze kiln\n", self.api.notes["n_kiln"]["body"])
        self.call(t, "add_line", note="Kiln Studio", text="Wedge the stoneware", after_line=2, nested=True)
        lines = self.api.notes["n_kiln"]["body"].split("\n")
        self.assertEqual(lines[2], "    - [ ] Wedge the stoneware")
        self.call(t, "add_line", note="Bike Co-op", text="Order rim tape")
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP + "- [ ] Order rim tape\n")
        self.call(t, "remove_line", note="Bike Co-op", line=1, expect="Return the spoke wrench")
        self.assertEqual(self.api.notes["n_coop"]["body"], "- [ ] Patch the demo tube\n- [ ] Order rim tape\n")
        self.assertEqual(t.writes, 6)

    def test_a_line_that_changed_is_refused(self):
        out = self.call(self.tools(), "tick_line", note="Bike Co-op", line=1, expect="Patch the demo tube")
        self.assertIn("now reads", out["error"])
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)

    def test_no_line_no_note_no_checkbox(self):
        t = self.tools()
        self.assertIn("no line 9", self.call(t, "tick_line", note="Bike Co-op", line=9)["error"])
        self.assertIn("No list called", self.call(t, "tick_line", note="Garden", line=1)["error"])
        self.assertIn("no checkbox", self.call(t, "tick_line", note="Kiln Studio", line=1)["error"])
        self.assertIn("no tool named", self.call(t, "delete_note", note="Kiln Studio")["error"])

    def test_a_whole_note_is_never_cleared(self):
        t = self.tools()
        self.call(t, "remove_line", note="Bike Co-op", line=1)
        out = self.call(t, "remove_line", note="Bike Co-op", line=1)
        self.assertIn("empty", out["error"])
        self.assertEqual(self.api.notes["n_coop"]["body"], "- [ ] Patch the demo tube\n")

    def test_routine_notes_are_never_written(self):
        out = self.call(self.tools(), "untick_line", note="Workshop Opening", line=1)
        self.assertIn("routine", out["error"])
        self.assertEqual(self.api.notes["n_open"]["body"], OPENING)
        self.assertEqual(self.api.updates, [])

    def test_nothing_written_when_writing_is_off(self):
        self.sched.config.joplin.write_back = False
        self.assertIn("isn't allowed", self.call(self.tools(), "tick_line", note="n_coop", line=1)["error"])
        self.assertEqual(self.api.updates, [])
        self.assertEqual(self.sched.state_db.outbox_pending(), [])

    def test_every_write_is_journaled_and_logged(self):
        t = self.tools()
        self.call(t, "tick_line", note="Bike Co-op", line=2)
        rows = t.journal.entries()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["kind"], rows[0]["verb"], rows[0]["note_id"]), ("note", "tick_line", "n_coop"))
        self.assertEqual(rows[0]["before"], COOP)
        self.assertIn("- [x] Patch the demo tube", rows[0]["after"])
        from thirties_core.joplin_writeback import WriteLog
        logged = WriteLog(self.sched.state_db).since()
        self.assertEqual(logged[-1]["op"]["op"], "agent_edit")
        self.assertEqual(logged[-1]["removed"], ["- [ ] Patch the demo tube"])

    def test_undo_takes_back_only_the_last_write(self):
        t = self.tools()
        self.call(t, "tick_line", note="Bike Co-op", line=1)
        self.call(t, "edit_line", note="Kiln Studio", line=2, text="Mix the tenmoku batch")
        ok, said = t.undo_last()
        self.assertTrue(ok, said)
        self.assertEqual(self.api.notes["n_kiln"]["body"], KILN)
        self.assertIn("- [x] Return the spoke wrench", self.api.notes["n_coop"]["body"])
        ok, _ = t.undo_last()
        self.assertTrue(ok)
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)
        ok, said = t.undo_last()
        self.assertFalse(ok)
        self.assertIn("no change", said)

    def test_undo_refuses_a_note_changed_since(self):
        t = self.tools()
        self.call(t, "tick_line", note="Bike Co-op", line=1)
        self.api.notes["n_coop"]["body"] += "- [ ] Typed in by hand\n"
        ok, said = t.undo_last()
        self.assertFalse(ok)
        self.assertIn("changed since", said)
        self.assertIn("Typed in by hand", self.api.notes["n_coop"]["body"])


class TestPlanTools(AgentModeCase):

    def test_read_calendar_and_now(self):
        t = self.tools()
        cal = self.call(t, "read_calendar")
        self.assertEqual([(e["title"], e["start"], e["end"]) for e in cal["events"]],
                         [("Kiln vendor call", "14:35", "15:25")])
        now = self.call(t, "now")
        self.assertEqual((now["now"][:10], now["now"][11:16]), (DAY.isoformat(), "11:10"))
        self.assertEqual(now["block"], "11:00-11:30")

    def test_set_plan_goes_into_the_apps_day_plan_and_undo_restores_it(self):
        db = self.sched.state_db
        old = EventSpan("old1", "Sort the sandpaper", at("16:20"), at("16:50"), SpanCategory.TASK)
        done = EventSpan("done1", "Oil the bandsaw", at("09:40"), at("10:05"), SpanCategory.ACTIVITY,
                         status=SpanStatus.DONE)
        db.upsert_span(old)
        db.upsert_span(done)
        t = self.tools()
        out = self.call(t, "set_plan", items=[
            {"title": "Load the bisque kiln", "start": "10:20", "length": 40, "task_ref": "t_kiln"},
            {"title": "Patch the demo tube", "start": "1:50 PM", "length": "25m", "note": "spare patches in drawer"}])
        self.assertEqual(out["replaced"], 1)
        plan, _ = self.sched.build_day_plan(DAY)
        mine = {s.title: s for s in plan.spans if s.source == "user"}
        self.assertNotIn("Sort the sandpaper", mine)
        self.assertIn("Oil the bandsaw", mine)  # what's done stays
        kiln = mine["Load the bisque kiln"]
        self.assertEqual((kiln.start_dt, kiln.end_dt - kiln.start_dt), (at("10:20"), timedelta(minutes=40)))
        self.assertEqual((kiln.category, kiln.task_id), (SpanCategory.TASK, "t_kiln"))
        self.assertEqual(mine["Patch the demo tube"].start_dt, at("13:50"))
        self.assertIsNone(kiln.given_start)  # a time Gemini picked: shown by its block, never to the minute
        self.assertTrue(any(s.title == "Kiln vendor call" for s in plan.spans))  # the calendar stays
        read = self.call(t, "read_plan")
        self.assertIn("Load the bisque kiln", [i["title"] for i in read["items"]])
        ok, _ = t.undo_last()
        self.assertTrue(ok)
        plan, _ = self.sched.build_day_plan(DAY)
        titles = {s.title for s in plan.spans if s.source == "user"}
        self.assertEqual(titles, {"Sort the sandpaper", "Oil the bandsaw"})

    def test_read_plan_marks_what_set_plan_keeps(self):
        db = self.sched.state_db
        db.upsert_span(EventSpan("rest1", "Lights out", at("22:40"), at("23:55"), SpanCategory.SLEEP,
                                 source="routine"))
        db.upsert_span(EventSpan("mine1", "Sort the sandpaper", at("16:20"), at("16:50"), SpanCategory.TASK))
        db.upsert_span(EventSpan("done1", "Oil the bandsaw", at("09:40"), at("10:05"), SpanCategory.ACTIVITY,
                                 status=SpanStatus.DONE))
        rows = {i["title"]: i for i in self.call(self.tools(), "read_plan")["items"]}
        self.assertEqual(rows["Lights out"]["stays"], "the app's own sleep")
        self.assertEqual(rows["Oil the bandsaw"]["stays"], "already done")
        self.assertNotIn("stays", rows["Sort the sandpaper"])  # set_plan replaces it

    def test_set_plan_never_adds_a_second_copy_of_an_item_that_stays(self):
        db = self.sched.state_db
        db.upsert_span(EventSpan("rest1", "Lights out", at("22:40"), at("23:55"), SpanCategory.SLEEP,
                                 source="routine"))
        t = self.tools()
        out = self.call(t, "set_plan", items=[
            {"title": "Load the bisque kiln", "start": "10:20", "length": 40},
            {"title": "lights  OUT", "start": "10:40 PM", "length": 75}])
        self.assertEqual(out["not_added"],
                         ["not added: lights  OUT (22:40) is an item that stays, already on the plan"])
        self.assertEqual([i["title"] for i in out["items"]], ["Load the bisque kiln"])
        plan, _ = self.sched.build_day_plan(DAY)
        self.assertEqual(sum(1 for s in plan.spans if s.title.lower() == "lights out"), 1)
        # the same title at another time is a new item, not a copy
        out = self.call(t, "set_plan", items=[{"title": "Lights out", "start": "9:20 PM", "length": 20}])
        self.assertNotIn("not_added", out)

    def test_set_plan_refuses_an_unreadable_item_and_changes_nothing(self):
        t = self.tools()
        out = self.call(t, "set_plan", items=[{"title": "Wedge clay", "start": "whenever", "length": 30}])
        self.assertIn("Item 1", out["error"])
        self.assertEqual(t.journal.entries(), [])


# --- the bridge and the MCP server ---

class TestTheJournalStaysOutOfReach(AgentModeCase):

    def test_the_journal_is_kept_beside_the_workspace_not_in_it(self):
        ws = agent_dir()
        path = route.journal_path(ws)
        self.assertNotIn(ws, path.parents)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        t = self.tools()
        self.call(t, "tick_line", note="Bike Co-op", line=1)
        self.assertTrue(path.is_file())
        self.assertFalse((ws / "journal.jsonl").exists())

    def test_a_journal_left_in_the_workspace_is_moved_out(self):
        ws = agent_dir()
        (ws / "journal.jsonl").write_text('{"kind": "lines"}\n')
        path = route.journal_path(ws)
        self.assertFalse((ws / "journal.jsonl").exists())
        self.assertIn('"kind"', path.read_text())


class TestBridgeAndServer(AgentModeCase):

    def test_a_tool_call_goes_through_the_socket(self):
        t = self.tools()
        sock = agent_dir() / "tools.sock"
        with ToolBridge(sock, t.call):
            self.assertEqual(stat.S_IMODE(sock.stat().st_mode), 0o600)
            text, failed = tools_server.relay(str(sock), "tick_line", {"note": "Bike Co-op", "line": 1})
            self.assertFalse(failed)
            self.assertIn("- [x] Return the spoke wrench", self.api.notes["n_coop"]["body"])
            text, failed = tools_server.relay(str(sock), "tick_line", {"note": "Bike Co-op", "line": 99})
            self.assertTrue(failed)
        self.assertFalse(sock.exists())
        text, failed = tools_server.relay(str(sock), "now", {})
        self.assertTrue(failed)
        self.assertIn("isn't answering", text)

    def test_mcp_messages(self):
        init = tools_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                    "params": {"protocolVersion": "2025-06-18"}}, "/nonexistent")
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", init["result"]["capabilities"])
        self.assertIsNone(tools_server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, "/x"))
        names = [t["name"] for t in tools_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                                                       "/x")["result"]["tools"]]
        self.assertEqual(names, ["read_lists", "add_line", "tick_line", "untick_line", "edit_line", "remove_line",
                                 "read_calendar", "read_plan", "set_plan", "now"])
        from thirties_core.agent_mode.tools import READ_TOOLS, WRITE_TOOLS
        self.assertEqual(set(names), set(READ_TOOLS + WRITE_TOOLS))
        unknown = tools_server.handle({"jsonrpc": "2.0", "id": 3, "method": "resources/list"}, "/x")
        self.assertEqual(unknown["error"]["code"], -32601)

    def test_the_server_runs_standalone_over_stdio(self):
        """As agy starts it: a separate python -I process, the standard library only, talking to the app."""
        t = self.tools()
        ws = agent_dir()
        prepare_workspace(ws)
        sock = ws / "tools.sock"
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "read_lists", "arguments": {"note": "Bike Co-op"}}}]
        with ToolBridge(sock, t.call):
            res = subprocess.run(["python3", "-I", str(ws / "bin" / "tools_server.py"), str(sock)],
                                 input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True,
                                 text=True, timeout=60, cwd=ws)
        out = [json.loads(l) for l in res.stdout.splitlines()]
        self.assertEqual([o["id"] for o in out], [1, 2])
        lines = json.loads(out[1]["result"]["content"][0]["text"])["notes"][0]["lines"]
        self.assertEqual(lines[0], "1: - [ ] Return the spoke wrench")


# --- the app's bookkeeping around a turn in Agent mode (route.before_the_agent, route.morning_built) ---

class AgentTurnCase(AgentModeCase):
    """Agent mode on, the background service running on the same data, and Gemini stood in for by a run that calls
    its tools over the real socket, the way agy's tool server does."""

    def setUp(self) -> None:
        super().setUp()
        from thirties_core.background import BackgroundService
        Settings(self.sched.state_db).set(agent_mode.SETTING, True)
        go = patch.object(guard, "check", return_value=guard.Verdict(True))
        go.start()
        self.addCleanup(go.stop)
        binary = patch.object(AgentSession, "agy_binary", return_value="/nonexistent/agy")
        binary.start()
        self.addCleanup(binary.stop)
        self.sched.config.assistant.message_level = "heavy"
        self.joplin.fetch_tasks.return_value = []
        self.desktop = []
        self.svc = BackgroundService(self.sched.config, lambda t, b, k: self.desktop.append((k, b)),
                                     scheduler=self.sched, joplin_engine=self.joplin, inference_engine=self.engine,
                                     sync_engine=MagicMock())
        self.svc.today = lambda: DAY
        self.svc.bridge = MagicMock()
        self.results = []

    def gemini_turn(self, *calls, reply="Done that.", ok=True):
        """Gemini's run: each (tool, args) called through the bridge, then its reply."""
        def run(session, text, day):
            for name, args in calls:
                text_out, _ = tools_server.relay(str(session.socket_path), name, args)
                self.results.append(json.loads(text_out))
            return TurnResult(ok, reply=reply if ok else "", error="" if ok else "agy failed")
        return patch.object(AgentSession, "run", run)

    def say(self, words: str, when: str, *calls, **kw) -> str:
        set_debug_time(at(when))
        with self.gemini_turn(*calls, **kw):
            return self.svc.manager().send_user_message(words)

    def kinds(self) -> list:
        return [k for k, _ in self.desktop]


class TestTheUserWrote(AgentTurnCase):

    def test_after_an_agent_turn_the_user_is_up_and_a_due_check_in_goes_out(self):
        from thirties_core.wake import user_is_up
        self.tiles()
        self.assertEqual(self.say("the clay's wedged, tiles next", "08:45"), "Done that.")
        self.assertEqual(self.sched.state_db.get_sync_meta("last_user_message_at"), at("08:45").isoformat())
        self.assertTrue(user_is_up(self.sched.state_db, self.svc.manager().day_plan, at("08:45")))
        self.assertTrue(self.svc._talking(at("08:45")))  # what waits while they talk waits, as after any turn
        self.svc.tick(at("10:45"))  # the tiles' thirty is over, plus the grace period
        asked = [b for k, b in self.desktop if k == "checkin"]
        self.assertEqual(len(asked), 1)
        self.assertIn("Glaze the test tiles", asked[0])

    def test_with_no_turn_the_same_check_in_waits(self):
        self.tiles()
        self.svc.tick(at("10:45"))  # nobody has written today: nothing to ask yet
        self.assertNotIn("checkin", self.kinds())

    def tiles(self):
        from tests.fixtures import morning_sent
        morning_sent(self.sched.state_db)  # these tests are about the check-in, not the morning
        self.sched.state_db.upsert_span(EventSpan("tiles", "Glaze the test tiles", at("09:15"), at("10:05"),
                                                  SpanCategory.TASK))

    def test_unanswered_check_ins_count_again_from_the_agent_turn(self):
        from thirties_core.away import UnansweredCheckins
        db = self.sched.state_db
        db.set_sync_meta("last_user_message_at", at("07:15").isoformat())
        count = UnansweredCheckins(db)
        count.sent()
        count.sent()
        self.assertTrue(count.paused())
        self.say("wedging clay now", "10:45")
        self.assertEqual(count.count(), 0)  # the user wrote: the check-ins aren't paused any more


class TestTheMorningAfterAnAgentBuild(AgentTurnCase):

    def plan_today(self, day=None):
        args = {"items": [{"title": "Wedge the stoneware", "start": "9:15 AM", "length": 35},
                          {"title": "Patch the demo tube", "start": "1:45 PM", "length": 50}]}
        if day:
            args["day"] = day
        return ("set_plan", args)

    def test_a_plan_set_for_today_counts_as_the_morning(self):
        db = self.sched.state_db
        self.say("morning, I'm up", "08:45", self.plan_today())
        self.assertTrue(self.results[0]["ok"])
        self.assertEqual(db.get_sync_meta(f"rollover_offered:{DAY.isoformat()}"), "in_conversation")
        self.assertEqual(db.get_sync_meta("morning_sent_at"), at("08:45").isoformat())
        self.svc.rollover(at("09:15"))  # the background's fallback morning: not again
        self.svc.tick(at("09:15"))
        self.assertNotIn("rollover", self.kinds())
        titles = [s.title for s in self.sched.build_day_plan(DAY)[0].spans if s.source == "user"]
        self.assertEqual(sorted(titles), ["Patch the demo tube", "Wedge the stoneware"])

    def test_a_turn_handed_to_the_usual_assistant_builds_no_second_morning(self):
        from thirties_core import morning
        self.say("morning, I'm up", "08:45", self.plan_today())
        self.engine.set_next_response({"role": "assistant", "content": "Usual reply.", "tool_calls": []})
        with patch.object(morning, "prepare", MagicMock(return_value=("", ""))) as prepare:
            out = self.say("what's after the clay?", "09:15", ok=False)
        self.assertTrue(out.endswith("Usual reply."))
        prepare.assert_not_called()

    def test_after_an_agent_morning_a_usual_turn_places_no_routine_steps(self):
        db = self.sched.state_db
        self.say("morning, I'm up", "08:45", self.plan_today())
        self.assertEqual(db.get_sync_meta(f"day_built_at:{DAY.isoformat()}"), at("08:45").isoformat())
        self.engine.set_next_response({"role": "assistant", "content": "Usual reply.", "tool_calls": []})
        self.say("what's after the clay?", "09:15", ok=False)  # handed to the usual assistant
        titles = [s.title for s in self.sched.build_day_plan(DAY)[0].spans if s.source != "calendar"]
        self.assertNotIn("Unlock the tool wall", titles)  # the routine isn't placed a second time
        self.assertNotIn("Switch on the dust extractor", titles)
        self.assertIn("Wedge the stoneware", titles)

    def test_the_day_is_set_up_before_the_agent_looks_even_when_it_sets_no_plan(self):
        db = self.sched.state_db
        self.say("is the kiln free?", "08:45", reply="It is.")  # no plan set: no morning yet
        self.assertTrue(db.get_sync_meta(f"day_set_up:{DAY.isoformat()}"))  # set up before Gemini looked
        self.engine.set_next_response({"role": "assistant", "content": "Usual morning.", "tool_calls": []})
        self.say("what's after the clay?", "09:15", ok=False)
        self.assertNotIn('"by": "Agent mode"', db.get_sync_meta(f"day_set_up:{DAY.isoformat()}"))

    def test_when_the_agent_fails_before_building_the_day_the_usual_assistant_builds_it(self):
        from thirties_core import morning
        db = self.sched.state_db
        self.engine.set_next_response({"role": "assistant", "content": "Usual morning.", "tool_calls": []})
        with patch.object(morning, "prepare", MagicMock(return_value=("", ""))) as prepare:
            out = self.say("morning, I'm up", "08:45", ok=False)  # Gemini fails on the day's first turn
        self.assertTrue(out.endswith("Usual morning."))
        prepare.assert_called_once()  # the morning is built in that turn, by the usual assistant
        self.assertTrue(morning.is_done(db, DAY))
        self.svc.rollover(at("09:15"))  # and nothing builds it again
        self.engine.set_next_response({"role": "assistant", "content": "Usual reply.", "tool_calls": []})
        with patch.object(morning, "prepare", MagicMock(return_value=("", ""))) as again:
            self.say("what's after the clay?", "09:15", ok=False)
        again.assert_not_called()

    def test_an_answered_turn_without_a_plan_still_counts_as_the_morning(self):
        db = self.sched.state_db
        self.say("is the kiln free?", "08:45", reply="It is.")  # only a question: the app set the day up before it
        self.assertEqual(db.get_sync_meta(f"rollover_offered:{DAY.isoformat()}"), "in_conversation")
        self.svc.rollover(at("09:15"))  # and the background never builds a morning over it
        self.assertNotIn("rollover", self.kinds())

    def test_the_morning_reset_and_the_routines_come_before_the_agent_looks(self):
        db = self.sched.state_db
        seen = []

        def run(session, text, day):
            seen.append(self.api.notes["n_open"]["body"])
            return TurnResult(True, reply="Morning.")
        set_debug_time(at("08:45"))
        with patch.object(AgentSession, "run", run), \
                patch("thirties_core.routines.RoutineTools.set_up_current", autospec=True,
                      return_value="") as routines:
            self.svc.manager().send_user_message("up and about")
        self.assertEqual(seen, ["- [ ] Unlock the tool wall\n- [ ] Switch on the dust extractor\n"])
        self.assertEqual(db.get_sync_meta(f"day_started:{DAY.isoformat()}"), "done")
        routines.assert_called_once()  # the routines go on before Gemini looks, as before a usual turn

    def test_the_routine_steps_are_on_the_plan_when_the_agent_reads_it(self):
        from thirties_core import routine_profile
        routine_profile.save_placement(self.svc.manager().tools.assistant.routines, "Workshop Opening", [
            {"time": "9:00 AM", "items": ["Unlock the tool wall", "Switch on the dust extractor"]}])
        seen = []

        def run(session, text, day):
            seen.append(json.loads(tools_server.relay(str(session.socket_path), "read_plan", {})[0]))
            return TurnResult(True, reply="Morning.")
        set_debug_time(at("08:45"))
        with patch.object(AgentSession, "run", run):
            self.svc.manager().send_user_message("up and about")
        titles = [i["title"] for i in seen[0]["items"]]
        self.assertIn("Unlock the tool wall", titles)  # the routine's steps, put on by the app
        self.assertIn("Switch on the dust extractor", titles)

    def test_the_agent_is_told_what_the_set_up_put_on_once(self):
        from thirties_core import routine_profile
        routine_profile.save_placement(self.svc.manager().tools.assistant.routines, "Workshop Opening", [
            {"time": "9:00 AM", "items": ["Unlock the tool wall", "Switch on the dust extractor"]}])
        sent = []

        def run(session, text, day):
            sent.append(text)
            return TurnResult(True, reply="Morning.")
        m = self.svc.manager()
        with patch.object(AgentSession, "run", run):
            set_debug_time(at("08:45"))
            m.send_user_message("up and about")
            set_debug_time(at("09:15"))
            m.send_user_message("kiln next?")
        head, words = sent[0].split(f"\n\n{route.FROM_USER}\n")
        self.assertTrue(head.startswith("(From Thirties, not the person:"))
        self.assertIn("Workshop Opening at 9:00 AM", head)  # what went on, in the set-up's own summary
        self.assertEqual(words, "up and about")
        self.assertEqual(sent[1], "kiln next?")  # once a day: later turns go as written


class TestQueuedListWrites(AgentModeCase):

    def outbox(self):
        return [json.loads(r["op"]) for r in self.sched.state_db.outbox_pending()]

    def test_with_joplin_closed_a_write_waits_and_lands_when_it_is_back(self):
        from thirties_core.joplin_writeback import JoplinWriter, WriteLog
        t = self.tools()
        t.turn = "[app] got the wrench back to the co-op, add rim tape"
        self.api.up = False
        ticked = self.call(t, "tick_line", note="Bike Co-op", line=1, expect="Return the spoke wrench")
        added = self.call(t, "add_line", note="Bike Co-op", text="Order rim tape")
        self.assertTrue(ticked["ok"] and added["ok"])
        self.assertIn("Joplin", added["waiting"])
        self.assertEqual(added["lines"][2], "3: - [ ] Order rim tape")  # as it will be: both waiting changes in
        self.assertEqual(added["lines"][0], "1: - [x] Return the spoke wrench")
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)
        self.assertEqual([op["verb"] for op in self.outbox()], ["tick_line", "add_line"])
        read = self.call(t, "read_lists", note="Bike Co-op")["notes"][0]["lines"]
        self.assertEqual(read[:2], ["1: - [x] Return the spoke wrench", "2: - [ ] Patch the demo tube"])
        # a line typed in on the phone meanwhile: the tick still finds its line by its words
        self.api.notes["n_coop"]["body"] = "- [ ] Count the inner tubes\n" + COOP
        self.api.up = True
        self.assertEqual(JoplinWriter(self.sched.config, self.sched.state_db, self.api).flush(launch=False), 2)
        self.assertEqual(self.api.notes["n_coop"]["body"],
                         "- [ ] Count the inner tubes\n- [x] Return the spoke wrench\n- [ ] Patch the demo tube\n"
                         "- [ ] Order rim tape\n")
        self.assertEqual(self.outbox(), [])
        logged = [r for r in WriteLog(self.sched.state_db).since() if r["op"].get("op") == "agent_edit"]
        self.assertEqual(len(logged), 2)
        self.assertTrue(all(r["turn"] == t.turn for r in logged))  # why, as every write of a turn says

    def test_the_background_delivers_it(self):
        from thirties_core.background import BackgroundService
        self.api.up = False
        self.call(self.tools(), "edit_line", note="Kiln Studio", line=6, text="Load the glaze kiln")
        self.api.up = True
        self.joplin.fetch_tasks.return_value = []
        svc = BackgroundService(self.sched.config, lambda *a: None, scheduler=self.sched, joplin_engine=self.joplin,
                                inference_engine=self.engine, sync_engine=MagicMock())
        svc.deliver_outbox()
        self.assertIn("- [ ] Load the glaze kiln\n", self.api.notes["n_kiln"]["body"])

    def test_undo_of_a_waiting_write_takes_it_out_of_the_outbox(self):
        from thirties_core.joplin_writeback import JoplinWriter
        t = self.tools()
        self.api.up = False
        self.call(t, "tick_line", note="Bike Co-op", line=2)
        ok, said = t.undo_last()
        self.assertTrue(ok, said)
        self.assertIn("waiting", said)
        self.assertEqual(self.outbox(), [])
        self.api.up = True
        JoplinWriter(self.sched.config, self.sched.state_db, self.api).flush(launch=False)
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)

    def test_undo_after_it_was_delivered_puts_the_note_back(self):
        from thirties_core.joplin_writeback import JoplinWriter
        t = self.tools()
        self.api.up = False
        self.call(t, "remove_line", note="Kiln Studio", line=4, expect="Label the shelf bins")
        self.api.up = True
        JoplinWriter(self.sched.config, self.sched.state_db, self.api).flush(launch=False)
        self.assertNotIn("Label the shelf bins", self.api.notes["n_kiln"]["body"])
        ok, said = t.undo_last()
        self.assertTrue(ok, said)
        self.assertEqual(self.api.notes["n_kiln"]["body"], KILN)

    def test_a_waiting_write_whose_line_went_is_set_aside_not_guessed(self):
        from thirties_core.joplin_writeback import JoplinWriter
        self.api.up = False
        self.call(self.tools(), "tick_line", note="Bike Co-op", line=2)
        self.api.notes["n_coop"]["body"] = "- [ ] Return the spoke wrench\n- [ ] Patch both demo tubes\n"
        self.api.up = True
        self.assertEqual(JoplinWriter(self.sched.config, self.sched.state_db, self.api).flush(launch=False), 0)
        self.assertEqual(self.api.notes["n_coop"]["body"],
                         "- [ ] Return the spoke wrench\n- [ ] Patch both demo tubes\n")
        self.assertEqual(self.outbox(), [])  # parked, never retried

    def test_a_hidden_detail_left_in_the_words_is_never_written_or_queued(self):
        t = self.tools()
        t.turn = "[app] deposit slip please"
        for up in (True, False):
            self.api.up = up
            out = self.call(t, "add_line", note="Bike Co-op", text="Pay the deposit with [password 7]")
            self.assertIn("hidden detail", out["error"])
        self.assertEqual(self.outbox(), [])
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)


class TestPrivacyShield(AgentModeCase):

    CARD = "4111 1111 1111 1111"
    HIDDEN = "Book the hearing check with the audiologist (ask about the ringing and bring the old referral letter)"
    PRIVATE_LINE = "Ear protection for the bandsaw days, foam not the band kind"

    def setUp(self) -> None:
        super().setUp()
        from thirties_core.privacy import SHIELD
        kept = (list(SHIELD._private_lines), list(SHIELD._private_items))

        def put_back():
            SHIELD._private_lines, SHIELD._private_items = kept
        self.addCleanup(put_back)
        self.api.notes["n_kiln"]["body"] = KILN + f"- [ ] Pay the glaze order with card {self.CARD}\n"
        self.api.notes["n_ear"] = {"id": "n_ear", "title": "Health log",
                                   "body": f"- [ ] {self.HIDDEN}\n{self.PRIVATE_LINE}\n"}

    def test_what_the_tools_send_back_goes_through_the_shield(self):
        from thirties_core.privacy import PRIVATE_BODY, SHIELD
        text = self.tools().call("read_lists", {})
        self.assertNotIn(self.CARD, text)
        self.assertIn(SHIELD.redact(self.CARD), text)
        self.assertNotIn(self.PRIVATE_LINE, text)
        self.assertIn(PRIVATE_BODY, text)
        self.assertNotIn("referral letter", text)
        self.assertIn("1: - [ ] Book the hearing check with the audiologist", text)
        error = self.tools().call("tick_line", {"note": "Kiln Studio", "line": 7, "expect": "Sieve it twice"})
        self.assertNotIn(self.CARD, error)  # an error that quotes the line, too

    def test_what_gemini_sends_has_the_real_words_put_back_before_it_is_written(self):
        from thirties_core.privacy import SHIELD
        t = self.tools()
        self.call(t, "read_lists")
        shown = SHIELD.redact(self.CARD)
        out = self.call(t, "edit_line", note="Kiln Studio", line=7, expect=f"Pay the glaze order with card {shown}",
                        text=f"Pay the glaze and kiln shelf order with card {shown}")
        self.assertTrue(out["ok"], out)
        self.assertIn(f"- [ ] Pay the glaze and kiln shelf order with card {self.CARD}\n",
                      self.api.notes["n_kiln"]["body"])
        # a private item it only saw shortened: reworded, its hidden detail stays in the list
        out = self.call(t, "edit_line", note="Health log", line=1,
                        expect="Book the hearing check with the audiologist",
                        text="Book the hearing check for Thursday")
        self.assertTrue(out["ok"], out)
        first = self.api.notes["n_ear"]["body"].split("\n")[0]
        self.assertEqual(first, "- [ ] Book the hearing check for Thursday (ask about the ringing and bring the old "
                                "referral letter)")

    def test_the_users_message_is_shielded_and_the_reply_restored(self):
        from thirties_core.privacy import SHIELD
        sent = []

        def runner(cmd, **kw):
            sent.append(json.loads(kw["input"])["message"]["content"])
            return subprocess.CompletedProcess(cmd, 0, stdout=agy_stream(
                f"Paid with {SHIELD.redact(self.CARD)}.", "conv-p5"), stderr="")
        session = AgentSession(runner=runner)
        with patch.object(AgentSession, "agy_binary", return_value="/opt/agy"):
            out = session.run(f"pay the glaze order with {self.CARD}", DAY)
        self.assertNotIn(self.CARD, sent[0])
        self.assertIn(SHIELD.redact(self.CARD), sent[0])
        self.assertEqual(out.reply, f"Paid with {self.CARD}.")


if __name__ == "__main__":
    unittest.main()
