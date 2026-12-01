"""Agent mode's swappable brain (thirties_core/agent_mode/): the second brain, another model's CLI, and the setting
that picks it.

No model is ever run here: the CLI is a stand-in runner whose stream-json output copies the real one's form (an init
event, the assistant's message, a rate-limit event, the final result).
"""

from __future__ import annotations

import json
import re
import stat
import os
import subprocess
import unittest
from pathlib import Path
from datetime import timedelta
from unittest.mock import MagicMock, patch

from tests.fixtures import temp_dir, DAY
from tests.test_agent_mode import AgentModeCase
from thirties_core import agent_mode
from thirties_core.agent_mode import claude_brain as cli_brain, guard, route
from thirties_core.agent_mode.session import (AGY_DIR, BRIEF, AgentBrain, AgentSession, AgyBrain, TurnResult,
                                              agent_dir, prepare_workspace)
from thirties_core.settings import Settings

CliBrain, CLI_NAME, CLI_DIR, MEMORY_ENV = cli_brain.CliBrain, cli_brain.CLI_NAME, cli_brain.CLI_DIR, \
    cli_brain.MEMORY_ENV  # the second brain's module, imported once
SESSION = "5e55a0c1-0000-4000-8000-00000000c1a7"  # invented
OTHER_SESSION = "5e55a0c1-0000-4000-8000-0000000b1ce0"
STAND_IN = "/opt/model-cli"  # where the stand-in CLI "is"
LEDGER_MODEL = f"{CLI_NAME}:{cli_brain.DEFAULT_CLI_MODEL}"


def cli_stream(reply: str, session_id: str = SESSION, is_error: bool = False, subtype: str = "success",
               limit: str = "allowed", api_error_status=None, cost: float = 0.0213, duration_ms: int = 1840) -> str:
    """What the CLI prints with -p --output-format stream-json --verbose for one turn."""
    usage = {"input_tokens": 12, "output_tokens": 48, "cache_creation_input_tokens": 900,
             "cache_read_input_tokens": 3100}
    return "\n".join(json.dumps(e) for e in (
        {"type": "system", "subtype": "init", "session_id": session_id, "cwd": "/x", "tools": [],
         "mcp_servers": [{"name": "thirties", "status": "connected"}], "model": "stand-in-model",
         "permissionMode": "dontAsk"},
        {"type": "assistant", "session_id": session_id,
         "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}},
        {"type": "rate_limit_event", "session_id": session_id,
         "rate_limit_info": {"status": limit, "rateLimitType": "five_hour"}},
        {"type": "result", "subtype": subtype, "is_error": is_error, "result": reply, "session_id": session_id,
         "duration_ms": duration_ms, "total_cost_usd": cost, "num_turns": 2, "api_error_status": api_error_status,
         "usage": usage},
    )) + "\n"


def flag(cmd: list, name: str) -> str:
    return cmd[cmd.index(name) + 1]


TEST_PROFILE = "/srv/kiln-studio/cli-profile"  # an invented profile folder


class TestTheProfileFolder(unittest.TestCase):

    def test_only_a_folder_chosen_on_purpose_counts(self):
        self.assertEqual(cli_brain.chosen_profile(TEST_PROFILE), TEST_PROFILE)
        self.assertEqual(cli_brain.chosen_profile("  "), "")
        self.assertEqual(cli_brain.chosen_profile("relative/folder"), "")
        self.assertEqual(cli_brain.chosen_profile(str(Path.home() / f".{CLI_NAME}")), "")  # the CLI's own default
        self.assertEqual(cli_brain.chosen_profile(f"~/.{CLI_NAME}"), "")

    def test_the_default_folder_is_refused_however_it_is_written(self):
        home = Path(temp_dir("thirties_cli_home_"))
        default = home / f".{CLI_NAME}"
        default.mkdir()
        (home / "alias").symlink_to(default)  # a link to it
        (home / "elsewhere").mkdir()
        with patch.dict(os.environ, {"HOME": str(home)}):
            for written in (str(default), f"{default}/", f"{default}/../.{CLI_NAME}", str(home / "alias"),
                            f"{home}/elsewhere/../.{CLI_NAME}", str(default / "inner"),
                            f"~/.{CLI_NAME}/../.{CLI_NAME}"):
                with self.subTest(written=written):
                    self.assertEqual(cli_brain.chosen_profile(written), "")
            self.assertEqual(cli_brain.chosen_profile(str(home / "elsewhere")), str(home / "elsewhere"))


@unittest.skipIf(any((Path(d) / CLI_NAME).exists() for d in ("/usr/local/bin", "/usr/bin")),
                 "the CLI is installed system-wide on this machine")
class TestFindingTheProgramFromTheFlatpak(unittest.TestCase):
    """Inside the Flatpak the host's own folders can't be seen: the host is asked where the CLI is."""

    def setUp(self) -> None:
        self.sandbox_home = Path(temp_dir("thirties_cli_sandbox_"))  # nothing installed where the sandbox can see
        self.host_home = Path("/home/quill")  # invented, and never looked at from here
        self.asked = []

    def host_with(self, *installed):
        def run(cmd, **kwargs):
            self.asked.append(cmd)
            return subprocess.CompletedProcess(cmd, 0 if cmd[-1] in installed else 1)
        return run

    def look(self, runner, flatpak=True):
        with patch.dict(os.environ, {"HOME": str(self.sandbox_home), "PATH": str(self.sandbox_home)}), \
                patch.object(cli_brain, "in_flatpak", return_value=flatpak), \
                patch("thirties_core.inference.get_host_home", return_value=self.host_home):
            return cli_brain.look_for_cli(None, runner=runner)

    def test_the_host_copy_in_its_own_folder_is_found(self):
        place = str(self.host_home / ".local" / "bin" / CLI_NAME)
        self.assertEqual(self.look(self.host_with(place)), place)
        self.assertEqual(self.asked[0], ["flatpak-spawn", "--host", "test", "-x", place])

    def test_a_system_wide_host_copy_is_found(self):
        self.assertEqual(self.look(self.host_with(f"/usr/bin/{CLI_NAME}")), f"/usr/bin/{CLI_NAME}")

    def test_none_on_the_host_means_none_so_the_usual_assistant_answers(self):
        self.assertIsNone(self.look(self.host_with()))
        self.assertEqual(len(self.asked), 3)

    def test_a_host_that_cant_be_asked_means_none(self):
        def broken(cmd, **kwargs):
            raise OSError("no portal")
        self.assertIsNone(self.look(broken))

    def test_outside_the_flatpak_the_host_is_never_asked(self):
        self.assertIsNone(self.look(self.host_with(f"/usr/bin/{CLI_NAME}"), flatpak=False))
        self.assertEqual(self.asked, [])


class SecondBrainCase(AgentModeCase):
    """The agy test set-up, with the second brain picked and its CLI stood in for."""

    def setUp(self) -> None:
        super().setUp()
        self.sched.config.assistant.agent_brain = CLI_NAME
        self.sched.config.assistant.agent_cli_profile = TEST_PROFILE
        binary = patch.object(CliBrain, "cli_binary", return_value=STAND_IN)
        binary.start()
        self.addCleanup(binary.stop)
        self.calls = []

    def brain(self, *outs, **kw) -> CliBrain:
        """A second brain whose runs print ``outs`` in turn (each a CompletedProcess or a stdout string)."""
        queue = list(outs)

        def runner(cmd, **kwargs):
            self.calls.append((cmd, kwargs))
            out = queue.pop(0)
            if isinstance(out, BaseException):
                raise out
            return out if isinstance(out, subprocess.CompletedProcess) else \
                subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        kw.setdefault("profile", TEST_PROFILE)
        return CliBrain(runner=runner, **kw)

    def sent(self, i: int) -> dict:
        return json.loads(self.calls[i][1]["input"])

    def ledger_rows(self) -> list:
        """Each ledger line's model and outcome."""
        return [row.split("\t")[1:3] for row in self.ledger.read_text().splitlines()]


# --- the command ---

class TestTheCommand(SecondBrainCase):

    def command(self, session=None, effort="low", model="sonnet"):
        ws = agent_dir()
        brief, mcp, settings = cli_brain.prepare_cli_workspace(ws)
        return cli_brain.build_cli_command(STAND_IN, ws, brief, mcp, settings, model, effort, session, TEST_PROFILE), ws

    def test_it_runs_on_the_profile_folder_from_the_settings(self):
        cmd, _ = self.command()
        self.assertIn(f"{cli_brain.PROFILE_ENV}={TEST_PROFILE}", cmd[:cmd.index(STAND_IN)])  # by env, before it runs

    def test_headless_stream_json_with_only_the_thirties_tools(self):
        cmd, ws = self.command(SESSION, effort="high", model="opus")
        self.assertIn("-p", cmd)
        self.assertIn("--verbose", cmd)  # stream-json output needs it
        for name, value in (("--input-format", "stream-json"), ("--output-format", "stream-json"),
                            ("--tools", ""), ("--mcp-config", str(ws / CLI_DIR / "mcp.json")),
                            ("--settings", str(ws / CLI_DIR / "settings.json")),
                            ("--permission-mode", "dontAsk"), ("--allowedTools", "mcp__thirties__*"),
                            ("--model", "opus"), ("--system-prompt-file", str(ws / CLI_DIR / "brief.md")),
                            ("--effort", "high"), ("--resume", SESSION)):
            self.assertEqual(flag(cmd, name), value, name)
        self.assertEqual(cli_brain.ALLOWED_TOOLS, "mcp__thirties__*")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertIn("--disable-slash-commands", cmd)

    def test_never_skips_its_permission_checks(self):
        cmd, _ = self.command()
        self.assertEqual(flag(cmd, "--permission-mode"), "dontAsk")
        self.assertNotIn("bypassPermissions", cmd)
        self.assertFalse([part for part in cmd if "dangerously" in part], cmd)

    def test_the_persons_own_files_for_the_cli_are_kept_out(self):
        cmd, _ = self.command()
        # their instruction files and the CLI's automatic memory: the variables it reads, set on the call itself
        self.assertEqual(len(MEMORY_ENV), 2)
        self.assertTrue(all(v.endswith("=1") for v in MEMORY_ENV))
        self.assertEqual(cmd[:5], ["env", *MEMORY_ENV, f"{cli_brain.PROFILE_ENV}={TEST_PROFILE}", STAND_IN])
        # their settings files (and with them their hooks, plugins and permissions): none loaded
        self.assertEqual(flag(cmd, "--setting-sources"), "")
        settings = json.loads((agent_dir() / CLI_DIR / "settings.json").read_text())
        self.assertIs(settings["autoMemoryEnabled"], False)

    def test_a_new_session_has_no_resume_and_an_unknown_effort_is_left_out(self):
        cmd, _ = self.command(None, effort="")
        self.assertNotIn("--resume", cmd)
        self.assertNotIn("--effort", cmd)
        cmd, _ = self.command(None, effort="xhigh")
        self.assertEqual(flag(cmd, "--effort"), "xhigh")

    def test_inside_the_flatpak_it_runs_on_the_host(self):
        with patch.object(cli_brain, "in_flatpak", return_value=True):
            cmd, ws = self.command()
        self.assertEqual(cmd[:3], ["flatpak-spawn", "--host", f"--directory={ws}"])
        self.assertEqual(cmd[3:6], ["env", *MEMORY_ENV])  # the variables reach the host's CLI too

    def test_its_files_in_the_workspace(self):
        ws = agent_dir()
        prepare_workspace(ws)  # agy's, beside it: the same tool server
        brief, mcp, _settings = cli_brain.prepare_cli_workspace(ws)
        self.assertEqual(brief.read_text(), BRIEF)
        servers = json.loads(mcp.read_text())["mcpServers"]
        self.assertEqual(list(servers), ["thirties"])  # its one allowed server
        agy = json.loads((ws / AGY_DIR / "mcp_config.json").read_text())["mcpServers"]["thirties"]
        self.assertEqual((servers["thirties"]["command"], servers["thirties"]["args"]), (agy["command"], agy["args"]))
        self.assertEqual(servers["thirties"]["args"][-1], str(ws / "tools.sock"))
        self.assertFalse((ws / f".{CLI_NAME}").exists())  # nothing the CLI would read as project settings
        for f in (ws / CLI_DIR).iterdir():
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f.name)
        self.assertEqual(stat.S_IMODE((ws / CLI_DIR).stat().st_mode), 0o700)


# --- reading its output ---

class TestReadingTheOutput(SecondBrainCase):

    def test_the_reply_session_cost_time_and_usage(self):
        result, session, rejected = cli_brain.read_cli_output(cli_stream("The kiln is loaded."))
        self.assertEqual((result["result"], session, rejected), ("The kiln is loaded.", SESSION, False))
        self.assertEqual(cli_brain.read_cli_output("garbage"), (None, "", False))
        out = self.brain(cli_stream("The kiln is loaded.")).run("is the kiln loaded?", DAY)
        self.assertTrue(out.ok)
        self.assertEqual(out.reply, "The kiln is loaded.")
        self.assertEqual(out.conversation_id, SESSION)
        self.assertEqual((out.duration_ms, out.cost_usd), (1840, 0.0213))
        self.assertEqual(out.usage["cache_read_input_tokens"], 3100)
        self.assertEqual(out.usage["output_tokens"], 48)
        self.assertFalse(out.quota)

    def test_the_plans_limits_give_a_quota_result(self):
        stopped = [
            cli_stream("The run was stopped.", is_error=True, subtype="error_during_execution", limit="rejected"),
            cli_stream("API Error", is_error=True, api_error_status=429),
            cli_stream("Usage limit reached for this plan", is_error=True),
        ]
        runs = [subprocess.CompletedProcess([], 1, stdout=s, stderr="") for s in stopped]
        runs.append(subprocess.CompletedProcess([], 1, stdout="", stderr="Too many requests"))
        for run in runs:
            out = self.brain(run).run("hi", DAY)
            self.assertFalse(out.ok)
            self.assertTrue(out.quota, run)
        self.assertEqual(self.ledger_rows(), [[LEDGER_MODEL, cli_brain.LIMIT]] * len(runs))

    def test_another_error_is_not_the_quota(self):
        broken = cli_stream("The tool server didn't start.", is_error=True, subtype="error_during_execution")
        out = self.brain(subprocess.CompletedProcess([], 1, stdout=broken, stderr="")).run("hi", DAY)
        self.assertFalse(out.ok or out.quota)
        self.assertIn("tool server", out.error)
        self.assertEqual(self.ledger_rows(), [[LEDGER_MODEL, "error"]])

    def test_a_warning_still_answers(self):
        out = self.brain(cli_stream("Done.", limit="allowed_warning")).run("hi", DAY)
        self.assertTrue(out.ok and not out.quota)

    def test_out_of_time(self):
        out = self.brain(subprocess.TimeoutExpired([CLI_NAME], 5)).run("hi", DAY)
        self.assertFalse(out.ok)
        self.assertEqual(out.error, cli_brain.TOO_LONG)
        self.assertEqual(self.ledger_rows(), [[LEDGER_MODEL, "timeout"]])

    def test_not_installed(self):
        with patch.object(CliBrain, "cli_binary", return_value=None):
            out = self.brain().run("hi", DAY)
        self.assertFalse(out.ok)
        self.assertEqual(self.calls, [])


# --- one session per day ---

class TestOneSessionPerDay(SecondBrainCase):

    def test_a_turn_resumes_the_days_session_and_logs_the_call(self):
        brain = self.brain(cli_stream("Sure.", SESSION), cli_stream("Patched.", SESSION))
        first = brain.run("load the kiln after the vendor call", DAY)
        second = brain.run("and the tube patch?", DAY)
        self.assertTrue(first.ok and second.ok)
        self.assertNotIn("--resume", self.calls[0][0])
        self.assertEqual(flag(self.calls[1][0], "--resume"), SESSION)
        self.assertEqual(self.sent(0), {"type": "user", "message": {"role": "user",
                                                                    "content": "load the kiln after the vendor call"}})
        # the instructions go in as the system prompt
        self.assertNotIn("personal assistant", self.sent(0)["message"]["content"])
        self.assertEqual(self.calls[0][1]["cwd"], agent_dir())
        self.assertEqual(brain.sessions.get(DAY), SESSION)
        self.assertTrue((agent_dir() / cli_brain.SESSIONS_FILE).is_file())
        self.assertFalse((agent_dir() / "conversations.json").exists())  # agy's ids are its own
        rows = self.ledger.read_text().splitlines()
        self.assertEqual([r.split("\t")[1:] for r in rows], [[LEDGER_MODEL, "ok", agent_mode.CALLER]] * 2)

    def test_the_next_day_starts_a_new_session(self):
        brain = self.brain(cli_stream("Sure.", SESSION), cli_stream("Morning.", OTHER_SESSION))
        brain.run("hi", DAY)
        brain.run("hi again", DAY + timedelta(days=1))
        self.assertNotIn("--resume", self.calls[1][0])
        self.assertEqual(brain.sessions.get(DAY + timedelta(days=1)), OTHER_SESSION)
        self.assertEqual(brain.sessions.get(DAY), SESSION)

    def test_a_lost_session_starts_a_new_one(self):
        gone = subprocess.CompletedProcess([], 1, stdout="",
                                           stderr=f"No conversation found with session ID: {OTHER_SESSION}")
        brain = self.brain(gone, cli_stream("Fresh.", SESSION))
        brain.sessions.set(DAY, OTHER_SESSION)
        out = brain.run("hello", DAY)
        self.assertTrue(out.ok)
        self.assertEqual(flag(self.calls[0][0], "--resume"), OTHER_SESSION)
        self.assertNotIn("--resume", self.calls[1][0])
        self.assertEqual(brain.sessions.get(DAY), SESSION)

    def test_a_turn_with_no_reply_is_asked_once_more_in_the_same_session(self):
        brain = self.brain(cli_stream("", SESSION), cli_stream("The slab roller is free.", SESSION))
        out = brain.run("is the slab roller free?", DAY)
        self.assertEqual(out.reply, "The slab roller is free.")
        self.assertEqual(flag(self.calls[1][0], "--resume"), SESSION)
        self.assertIn("without a reply", self.sent(1)["message"]["content"])


# --- the privacy shield ---

class TestTheShield(SecondBrainCase):

    CARD = "4111 1111 1111 1111"

    def test_the_users_message_is_shielded_and_the_reply_restored(self):
        from thirties_core.privacy import SHIELD
        brain = self.brain(cli_stream(f"Paid with {SHIELD.redact(self.CARD)}."))
        out = brain.run(f"pay the glaze order with {self.CARD}", DAY)
        sent = self.sent(0)["message"]["content"]
        self.assertNotIn(self.CARD, sent)
        self.assertIn(SHIELD.redact(self.CARD), sent)
        self.assertEqual(out.reply, f"Paid with {self.CARD}.")


# --- which brain: the setting ---

class TestPickingTheBrain(SecondBrainCase):

    def test_the_second_brain_by_default_agy_when_asked(self):
        self.sched.config.assistant.agent_brain = ""
        self.assertIsInstance(route.brain_for(self.manager()), CliBrain)
        from thirties_core.config import AssistantConfig
        self.assertEqual(AssistantConfig().agent_brain, CLI_NAME)
        self.sched.config.assistant.agent_brain = "agy"
        brain = route.brain_for(self.manager())
        self.assertIsInstance(brain, AgyBrain)
        self.assertIs(AgentSession, AgyBrain)  # the earlier name still works
        self.sched.config.assistant.agent_brain = "pottery-wheel"
        with self.assertLogs("thirties_core.agent_mode.route", "WARNING"):
            self.assertIsInstance(route.brain_for(self.manager()), CliBrain)
        for brain in (CliBrain(), AgyBrain()):
            self.assertIsInstance(brain, AgentBrain)
            self.assertEqual(brain.socket_path, agent_dir() / "tools.sock")

    def test_model_effort_and_timeout_from_the_settings(self):
        a = self.sched.config.assistant
        self.assertEqual(route.brain_for(self.manager()).effort, "medium")  # its own default, not agy's "low"
        a.agent_model, a.agent_cli_effort, a.agent_timeout_seconds = "opus", "high", 90.0
        brain = route.brain_for(self.manager())
        self.assertEqual((brain.model, brain.effort, brain.timeout), ("opus", "high", 90.0))
        a.agent_model = ""
        self.assertEqual(route.brain_for(self.manager()).model, cli_brain.DEFAULT_CLI_MODEL)
        a.agent_model = "gemini-4-hydrogen"  # left from when agy was the brain: not one of this CLI's models
        self.assertEqual(route.brain_for(self.manager()).model, cli_brain.DEFAULT_CLI_MODEL)
        self.assertEqual(cli_brain.cli_model("sonnet"), "sonnet")


# --- a turn routed to the second brain ---

class TestRoutingToTheSecondBrain(SecondBrainCase):

    def setUp(self) -> None:
        super().setUp()
        Settings(self.sched.state_db).set(agent_mode.SETTING, True)
        self.engine.chat = MagicMock(side_effect=AssertionError("the usual assistant was asked"))

    def test_it_answers_and_the_gemini_guard_is_never_read(self):
        never = patch.object(guard, "reading_from", side_effect=AssertionError("the Gemini guard was read"))
        agy = patch.object(AgyBrain, "run", side_effect=AssertionError("agy was run"))
        answer = "The kiln goes on after the vendor call."

        def answers(brain, text, day):
            return TurnResult(True, reply=answer)
        with never, agy, patch.object(CliBrain, "run", new=answers):
            out = self.manager().send_user_message("when does the kiln go on?")
        self.assertEqual(out, answer)
        self.assertTrue(CliBrain().verdict().go)

    def test_a_failed_run_names_its_model(self):
        del self.engine.chat  # the usual assistant takes this one
        self.engine.set_next_response({"role": "assistant", "content": "Usual reply.", "tool_calls": []})

        def fails(brain, text, day):
            return TurnResult(False, error="broken pipe in the stand-in")
        with patch.object(CliBrain, "run", new=fails):
            out = self.manager().send_user_message("one")
        self.assertTrue(out.startswith(route.CLI_FAILED_LINE), out)

    def test_the_plans_limit_says_so(self):
        del self.engine.chat  # the usual assistant takes this one
        self.engine.set_next_response({"role": "assistant", "content": "Usual reply.", "tool_calls": []})

        def stopped(brain, text, day):
            return TurnResult(False, error="stopped by its plan", quota=True)
        with patch.object(CliBrain, "run", new=stopped):
            out = self.manager().send_user_message("one")
        self.assertEqual(out, f"{route.CLI_PAUSED_LINE}\n\nUsual reply.")

    def test_its_lines_name_no_clock_time_and_name_its_model(self):
        for line in route.notices(CLI_NAME):
            self.assertIsNone(re.search(r"\d:\d\d", line), line)
            self.assertIn(route.CLI_MODEL_NAME, line)
            self.assertNotIn("Gemini", line)
        agy_lines = route.notices("agy")
        self.assertEqual(agy_lines[1:], (route.FAILED_LINE, route.CHANGED_LINE))
        self.assertTrue(agy_lines[0].startswith("Agent mode is paused while the Gemini"))


class TestNoProfileNoRun(SecondBrainCase):

    def test_with_no_profile_set_it_never_runs_and_the_usual_assistant_answers(self):
        self.sched.config.assistant.agent_cli_profile = ""
        Settings(self.sched.state_db).set(agent_mode.SETTING, True)
        self.engine.set_next_response({"role": "assistant", "content": "Usual reply.", "tool_calls": []})
        never = MagicMock(side_effect=AssertionError("the CLI was run without a profile"))
        with patch.object(subprocess, "run", never):
            out = self.manager().send_user_message("when does the kiln go on?")
        self.assertTrue(out.endswith("Usual reply."))
        never.assert_not_called()
        out = route.brain_for(self.manager()).run("when does the kiln go on?", DAY)
        self.assertEqual(out.error, cli_brain.NO_PROFILE)


if __name__ == "__main__":
    unittest.main()
