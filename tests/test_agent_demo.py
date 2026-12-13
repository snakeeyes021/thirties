"""Claude, harness-free (thirties_core/agent_demo/): the choice that hands each turn to a plain `claude` run.

No model and no `claude` is ever run here: the run is a stand-in, and the verbs run against a stand-in Joplin.
"""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests.fixtures import DAY, FakeJoplinAPI, at, event, make_scheduler, temp_dir
from thirties_core import agent_demo, assistant_choice
from thirties_core.agent_demo import calls, claude, route, workspace
from thirties_core.agent_demo.bridge import ToolBridge
from thirties_core.agent_demo.session import AGENT_DIR_ENV, TurnResult, agent_dir
from thirties_core.astronomy import set_debug_time
from thirties_core.conversation import ConversationManager
from thirties_core.inference import MockInferenceEngine
from thirties_core.lists import ListCatalog
from thirties_core.models import EventSpan, SpanCategory
from thirties_core.settings import Settings

KILN = ("# Glaze bench\n"
        "- [ ] Mix the celadon batch\n"
        "- [x] Label the shelf bins\n"
        "- [ ] Load the bisque kiln\n")
COOP = "- [ ] Return the spoke wrench\n- [ ] Patch the demo tube\n"
PRIVATE = "- [ ] Reread the sealed letters\n"


class DemoCase(unittest.TestCase):
    """A person's lists in a stand-in Joplin, their day in a temp state database, and a temp workspace."""

    def setUp(self) -> None:
        set_debug_time(at("11:10"))
        self.addCleanup(set_debug_time, None)
        self.ws = Path(temp_dir("thirties_agent_ws_")) / "workspace"
        env = patch.dict(os.environ, {AGENT_DIR_ENV: str(self.ws)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(agent_demo.ENV, None)
        ledger = patch("thirties_core.inference.AGY_LEDGER", Path(temp_dir("thirties_agent_ledger_")) / "calls.log")
        self.ledger = ledger.start()
        self.addCleanup(ledger.stop)
        self.sched = make_scheduler([event("ev1", "14:35", "15:25", "Kiln vendor call")])
        self.sched.config.joplin.write_back, self.sched.config.joplin.api_token = True, "tok"
        self.api = FakeJoplinAPI({
            "n_kiln": {"id": "n_kiln", "title": "Kiln Studio", "body": KILN},
            "n_coop": {"id": "n_coop", "title": "Bike Co-op", "body": COOP},
            "n_hush": {"id": "n_hush", "title": "Sealed", "body": PRIVATE},
        })
        self.joplin = MagicMock()
        self.joplin.api_client = self.api
        self.joplin.fetch_active_notes.side_effect = lambda: [
            {"id": nid, "title": n["title"], "source_notebook": "Projects", "body": n["body"]}
            for nid, n in self.api.notes.items()]
        ListCatalog(self.sched.state_db).set_role("n_hush", "ignore", "Sealed")
        self.engine = MockInferenceEngine()

    def manager(self) -> ConversationManager:
        plan, pending = self.sched.build_day_plan(DAY)
        return ConversationManager(plan, [], pending, self.sched, joplin_engine=self.joplin,
                                   inference_engine=self.engine, active_notes=[])

    def call(self, c: calls.Calls, name: str, **args) -> dict:
        return json.loads(calls.call(c, False, name, args))


class TestTheSwitch(DemoCase):

    def test_off_until_chosen_then_the_device_choice_wins(self):
        self.assertFalse(agent_demo.is_on(self.sched.config, self.sched.state_db))
        with patch.dict(os.environ, {agent_demo.ENV: "1"}):
            self.assertTrue(agent_demo.is_on(self.sched.config, self.sched.state_db))
        self.sched.config.assistant.agent_mode = True
        self.assertTrue(agent_demo.is_on(self.sched.config, self.sched.state_db))
        Settings(self.sched.state_db).set(agent_demo.SETTING, False)
        self.assertFalse(agent_demo.is_on(self.sched.config, self.sched.state_db))

    def test_the_old_switch_is_gone(self):
        from thirties_core.settings import SETTINGS
        self.assertNotIn("assistant.agent_demo", SETTINGS)
        self.assertIn("assistant.agent_cli_profile", SETTINGS)
        self.assertEqual(agent_demo.UNDO_COMMAND, "/agent-undo")

    def test_the_three_choices_are_named_as_approved(self):
        self.assertEqual([label for _key, label in assistant_choice.CHOICES],
                         ["Gemma (on-device, default)", "Gemini (developer debug mode)",
                          "Claude (harness-free developer debug mode)"])
        self.assertEqual(assistant_choice.settings_for(assistant_choice.AGENT)[0], (agent_demo.SETTING, True))


class TestTheProgram(unittest.TestCase):

    def test_the_default_profile_folder_never_counts_however_it_is_written(self):
        home = Path.home()
        (home / "elsewhere").mkdir(parents=True, exist_ok=True)
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        link = home / "elsewhere" / "link"
        if not link.exists():
            link.symlink_to(home / ".claude")
        for text in ("", "   ", "relative/folder", "~/.claude", str(home / ".claude"), str(home / ".claude" / "sub"),
                     f"{home}/elsewhere/../.claude", str(link), str(link / "sub")):
            with self.subTest(text=text):
                self.assertEqual(claude.chosen_profile(text), "")
        mine = str(home / "accounts" / "work")
        self.assertEqual(claude.chosen_profile(mine), mine)

    def test_the_model_and_the_outcomes(self):
        self.assertEqual(claude.cli_model(""), claude.DEFAULT_CLI_MODEL)
        self.assertEqual(claude.cli_model("gemini-4-hydrogen"), claude.DEFAULT_CLI_MODEL)
        self.assertEqual(claude.cli_model("opus"), "opus")
        self.assertEqual(claude.cli_outcome(0, {"result": "hi"}, False, ""), "ok")
        self.assertEqual(claude.cli_outcome(1, {"is_error": True, "result": "Usage limit reached"}, False, ""),
                         claude.LIMIT)
        self.assertEqual(claude.cli_outcome(1, None, True, ""), claude.LIMIT)
        self.assertEqual(claude.cli_outcome(1, None, False, "boom"), "error")

    def test_a_run_needs_a_chosen_account_folder_and_a_program(self):
        ws = Path(temp_dir("thirties_agent_run_"))
        with patch.object(claude, "find_cli", lambda *_a, **_k: None):
            self.assertEqual(claude.run(ws, "hi", date(2026, 1, 5), "").error, claude.NO_PROGRAM)
        with patch.object(claude, "find_cli", lambda *_a, **_k: "/bin/claude"):
            self.assertEqual(claude.run(ws, "hi", date(2026, 1, 5), "").error, claude.NO_PROFILE)

    def test_a_run_reads_the_reply_and_keeps_the_days_session(self):
        ws = Path(temp_dir("thirties_agent_run_"))
        seen = []

        def runner(cmd, **kw):
            seen.append(cmd)
            out = "\n".join(json.dumps(e) for e in (
                {"type": "system", "session_id": "s-1"},
                {"type": "result", "session_id": "s-1", "result": "All set.", "duration_ms": 5}))
            return MagicMock(returncode=0, stdout=out, stderr="")

        folder = str(Path.home() / "accounts" / "work")
        with patch.object(claude, "find_cli", lambda *_a, **_k: "/bin/claude"):
            first = claude.run(ws, "hi", date(2026, 1, 5), folder, runner=runner)
            second = claude.run(ws, "again", date(2026, 1, 5), folder, runner=runner)
        self.assertEqual((first.ok, first.reply), (True, "All set."))
        self.assertNotIn("--resume", seen[0])
        self.assertEqual(seen[1][seen[1].index("--resume") + 1], "s-1")
        self.assertIn(f"{claude.PROFILE_ENV}={folder}", seen[0])


class TestStateQueries(DemoCase):

    def setUp(self) -> None:
        super().setUp()
        self.sched.state_db.upsert_span(EventSpan("sq1", "Trim the drive belt", at("10:20"), at("10:50"),
                                                  SpanCategory.TASK, notes="spare belt in the blue bin"))
        self.c = calls.make_calls(self.manager())

    def spans(self) -> list:
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.sched.state_db.db_path)) as conn:
            return conn.execute("SELECT * FROM spans ORDER BY id").fetchall()

    def test_one_select_comes_back_as_columns_and_rows(self):
        out = self.call(self.c, "query_state", sql="SELECT id, deleted FROM spans WHERE id = 'sq1'")
        self.assertEqual(out, {"columns": ["id", "deleted"], "rows": [["sq1", 0]]})
        out = self.call(self.c, "query_state", sql="SELECT json_extract(data, '$.title') FROM spans WHERE id = ?",
                        params=["sq1"])
        self.assertEqual(out["rows"], [["Trim the drive belt"]])
        self.assertEqual(self.c.writes, 0)

    def test_anything_but_a_select_is_refused_and_nothing_changes(self):
        before = self.spans()
        for sql in ("DELETE FROM spans", "UPDATE spans SET deleted = 1", "DROP TABLE spans",
                    "PRAGMA query_only = OFF", "SELECT 1; DELETE FROM spans", "   ", "SELECT * FROM no_such_table"):
            with self.subTest(sql=sql):
                self.assertIn("error", self.call(self.c, "query_state", sql=sql))
        self.assertEqual(self.spans(), before)
        self.assertIn("one SELECT", self.call(self.c, "query_state", sql="DELETE FROM spans")["error"])

    def test_the_devices_own_settings_stay_out_of_reach(self):
        self.sched.state_db.set_setting("secret:telegram.bot_token", json.dumps("bot-token-kiln-7741"))
        for sql in ("SELECT * FROM local_settings", "SELECT count(*) FROM local_settings",
                    "WITH s AS (SELECT * FROM local_settings) SELECT * FROM s"):
            with self.subTest(sql=sql):
                text = calls.call(self.c, False, "query_state", {"sql": sql})
                self.assertIn("error", json.loads(text))
                self.assertNotIn("bot-token-kiln-7741", text)
        tables = [x["table"] for x in self.call(self.c, "describe_state")["tables"]]
        self.assertNotIn("local_settings", tables)
        self.assertIn("spans", tables)

    def test_a_note_set_to_be_ignored_never_shows(self):
        self.sched.state_db.set_sync_meta("seen_note", "n_hush")
        out = self.call(self.c, "query_state", sql="SELECT key, value FROM sync_meta WHERE value = 'n_hush'")
        self.assertEqual(out["rows"], [])
        roles = self.call(self.c, "query_state", sql="SELECT note_id FROM list_roles WHERE role = 'ignore'")
        self.assertEqual(roles["rows"], [])

    def test_rows_are_capped_and_a_long_query_is_stopped(self):
        out = self.call(self.c, "query_state", sql="WITH RECURSIVE k(x) AS (VALUES(1) UNION ALL SELECT x + 1 FROM k "
                                                   "WHERE x < 250) SELECT x FROM k")
        self.assertEqual(len(out["rows"]), calls.QUERY_ROWS)
        self.assertIn("narrow the query", out["more_rows"])
        with patch("thirties_core.agent_demo.calls.QUERY_SECONDS", 0.2):
            out = self.call(self.c, "query_state",
                            sql="WITH RECURSIVE k(x) AS (VALUES(1) UNION ALL SELECT x + 1 FROM k) "
                                "SELECT count(*) FROM k")
        self.assertIn("stopped", out["error"])


class TestTheVerbs(DemoCase):
    """The agent's one command reaches all of the app's verbs, and its changes can be taken back."""

    def test_bare_lists_the_verbs_and_the_two_reads(self):
        c = calls.make_calls(self.manager())
        text = self.call(c, "")["tools"]
        for name in ("look", "place", "lists", "undo", "replan", "describe_state", "query_state"):
            self.assertIn(name, text)
        self.assertIn("error", self.call(c, "set_plan"))  # the old tools are gone
        self.assertIn("error", self.call(c, "read_lists"))

    def test_a_list_change_is_journaled_and_the_undo_command_takes_it_back(self):
        manager = self.manager()
        c = calls.make_calls(manager, "[test] tick the batch")
        found = self.call(c, "find", text="Mix the celadon batch")
        self.assertTrue(found["ok"], found)
        item = found["data"]["items"][0]["id"]
        done = self.call(c, "lists", op="tick", line=item)
        self.assertTrue(done["ok"], done)
        self.assertIn("[x] Mix the celadon batch", self.api.notes["n_kiln"]["body"])
        self.assertTrue(done["undo_id"])
        self.assertEqual(c.writes, 1)
        said = agent_demo.undo_last(manager)
        self.assertIn("[ ] Mix the celadon batch", self.api.notes["n_kiln"]["body"])
        self.assertTrue(said)
        with self.sched.state_db._get_connection() as conn:
            origins = [r["origin"] for r in conn.execute("SELECT origin FROM verb_calls ORDER BY at")]
        self.assertIn("user_command", origins)

    def test_the_calls_carry_the_plan_and_assistant_tools(self):
        manager = self.manager()
        c = calls.make_calls(manager)
        self.assertIs(c.ctx.plan_tools, manager.tools)
        self.assertIs(c.ctx.assistant_tools, manager.tools.assistant)
        self.assertIsNotNone(c.ctx.assistant_tools)

    def test_period_show_and_candidates_work_for_the_agent(self):
        c = calls.make_calls(self.manager())
        shown = self.call(c, "period", op="show", period="week")
        self.assertTrue(shown["ok"], shown)
        self.assertIn("items", shown["data"])
        cands = self.call(c, "period", op="candidates", period="week")
        self.assertTrue(cands["ok"], cands)
        self.assertIn("candidates", cands["data"])

    def test_period_pin_and_unpin_are_journaled(self):
        manager = self.manager()
        c = calls.make_calls(manager, "[test] pin the batch")
        item = self.call(c, "find", text="Mix the celadon batch")["data"]["items"][0]["id"]
        pinned = self.call(c, "period", op="pin", period="week", items=[item])
        self.assertTrue(pinned["ok"], pinned)
        self.assertTrue(pinned["undo_id"])
        self.assertEqual(pinned["changed"][0]["kind"], "period")
        self.assertEqual(c.writes, 1)
        shown = self.call(c, "period", op="show", period="week")
        self.assertEqual([row["title"] for row in shown["data"]["items"]], ["Mix the celadon batch"])
        gone = self.call(c, "period", op="unpin", period="week", items=[item])
        self.assertTrue(gone["ok"], gone)
        self.assertTrue(gone["undo_id"])
        self.assertEqual(c.writes, 2)
        shown = self.call(c, "period", op="show", period="week")
        self.assertEqual(shown["data"]["items"], [])
        with self.sched.state_db._get_connection() as conn:
            logged = [r["verb"] for r in conn.execute("SELECT verb FROM verb_calls WHERE verb = 'period' AND dry_run = 0")]
        self.assertEqual(len(logged), 2)

    def test_period_pin_can_be_undone(self):
        manager = self.manager()
        c = calls.make_calls(manager, "[test] pin and undo")
        item = self.call(c, "find", text="Mix the celadon batch")["data"]["items"][0]["id"]
        pinned = self.call(c, "period", op="pin", period="week", items=[item])
        self.assertTrue(pinned["ok"], pinned)
        undone = self.call(c, "undo", id=pinned["undo_id"])
        self.assertTrue(undone["ok"], undone)
        shown = self.call(c, "period", op="show", period="week")
        self.assertEqual(shown["data"]["items"], [])

    def test_epic_history_answers_for_the_agent(self):
        c = calls.make_calls(self.manager())
        out = self.call(c, "history", kind="epic")
        self.assertTrue(out["ok"], out)
        self.assertIn("No epics yet", out["data"]["text"])

    def test_the_undo_command_with_nothing_to_undo_says_so(self):
        self.assertIn("nothing recent to undo", agent_demo.undo_last(self.manager()).lower())

    def test_a_dry_run_changes_nothing_and_counts_as_no_write(self):
        c = calls.make_calls(self.manager())
        found = self.call(c, "find", text="Patch the demo tube")
        out = self.call(c, "lists", op="tick", line=found["data"]["items"][0]["id"], dry_run=True)
        self.assertTrue(out["ok"], out)
        self.assertIn("[ ] Patch the demo tube", self.api.notes["n_coop"]["body"])
        self.assertEqual(c.writes, 0)

    def test_the_privacy_shield_setting_turns_placeholders_back_before_a_verb_acts(self):
        from thirties_core.privacy import SHIELD
        c = calls.make_calls(self.manager())
        words = "Mix the celadon batch"
        with patch.object(SHIELD, "restore", lambda s: s.replace("<<one>>", words)):
            out = json.loads(calls.call(c, True, "find", {"text": "<<one>>"}))
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(out["data"]["items"]), 1)


class TestTheTurn(DemoCase):

    class Item:
        def __init__(self, text: str) -> None:
            self.text, self.at, self.via = text, "", "app"

    def turn(self, result: TurnResult, text: str = "Which lists do I have?"):
        sent = []

        def fake_run(ws, said, day, profile, model, effort, timeout):
            sent.append(said)
            return result

        manager = self.manager()
        with patch.object(claude, "run", fake_run):
            done = agent_demo.take_turn(manager, [self.Item(text)], "app")
        return manager, done, sent

    def test_the_agent_is_told_what_changed_since_its_last_turn_and_the_recent_corrections(self):
        manager = self.manager()
        from thirties_core.verbs.journal import ensure_schema
        ensure_schema(self.sched.state_db)
        with self.sched.state_db._get_connection() as conn:
            conn.execute("INSERT INTO verb_calls (undo_id, at, verb, args, origin, ok, summary, message) "
                         "VALUES ('u_seed', '2999-01-01T00:00:00+00:00', 'place', '{}', 'assistant', 1, "
                         "'moved the glaze work', 'move it')")
            conn.execute("INSERT INTO corrections (at, undo_id, item_id, kind, via, field, assistant_set, user_set) "
                         "VALUES (?, 'u_seed', 'p:1', 'undo', 'undo', '', '', '')",
                         (datetime.now(timezone.utc).isoformat(),))
        self.sched.state_db.set_sync_meta(agent_demo.LAST_END, "2000-01-01T00:00:00+00:00")
        manager.brain.messages.append({"role": "assistant", "content": "Time for the kiln check."})
        sent = []

        def fake_run(ws, said, day, profile, model, effort, timeout):
            sent.append(said)
            return TurnResult(True, reply="Fine.")

        with patch.object(claude, "run", fake_run):
            reply, ok = agent_demo.take_turn(manager, [self.Item("hello")], "app")
        self.assertEqual((reply, ok), ("Fine.", True))
        said = sent[0]
        self.assertIn("## SINCE YOUR LAST TURN", said)
        self.assertIn("The app sent them: Time for the kiln check.", said)
        self.assertIn("## RECENT CORRECTIONS", said)
        self.assertTrue(said.rstrip().endswith("The user:\nhello"))
        self.assertIn(str(self.sched.state_db.db_path), said)

    def test_a_turn_with_nothing_new_has_no_empty_sections(self):
        _manager, done, sent = self.turn(TurnResult(True, reply="Ok."))
        self.assertEqual(done, ("Ok.", True))
        self.assertNotIn("## RECENT CORRECTIONS", sent[0])

    def test_a_failed_run_hands_the_turn_back_with_one_notice(self):
        manager, done, _sent = self.turn(TurnResult(False, error="boom"))
        self.assertIsNone(done)
        self.assertEqual(getattr(manager, route.NOTICE_KEY), route.CLI_FAILED_LINE)
        self.assertEqual(route.with_notice(manager, "Here."), f"{route.CLI_FAILED_LINE}\n\nHere.")
        manager, done, _sent = self.turn(TurnResult(False, error="Usage limit reached", quota=True))
        self.assertIsNone(done)
        self.assertEqual(getattr(manager, route.NOTICE_KEY), "")  # said once, until the agent answers again

    def test_a_run_that_raises_with_nothing_changed_goes_to_the_usual_assistant(self):
        manager = self.manager()

        def fake_run(ws, said, day, profile, model, effort, timeout):
            raise RuntimeError("stopped")

        with patch.object(claude, "run", fake_run):
            done = agent_demo.take_turn(manager, [self.Item("hello")], "app")
        self.assertIsNone(done)


class TestTheMorningFacts(DemoCase):
    """Due routines and anchors reach the agent as facts; the app places nothing behind its back."""

    def anchored(self) -> ConversationManager:
        manager = self.manager()
        manager.tools.execute("set_anchor", {"title": "Feed the fish", "time": "5:00 PM", "fixed": True})
        return manager

    def test_before_the_agent_hands_over_what_is_due_and_places_nothing(self):
        manager = self.anchored()
        facts = route.before_the_agent(manager)
        self.assertIn("Feed the fish", facts)
        self.assertIn("5:00 PM", facts)
        self.assertNotIn("Feed the fish", [s.title for s in manager.tools.day_plan.spans])
        self.assertEqual(manager.tools.assistant.routines.set_up_state(manager.day_plan.target_date), {})

    def test_the_facts_come_again_until_the_morning_is_done(self):
        from thirties_core import morning
        manager = self.anchored()
        self.assertIn("Feed the fish", route.before_the_agent(manager))
        self.assertIn("Feed the fish", route.before_the_agent(manager))
        morning.mark_done(self.sched.state_db, manager.day_plan.target_date, at("11:10"), "in_conversation")
        self.assertEqual(route.before_the_agent(manager), "")

    def test_the_wrapper_says_the_day_is_not_yet_set_up(self):
        manager = self.anchored()
        text = agent_demo._wrapper(manager, "Daily anchors: Feed the fish (usually 5:00 PM, 30m, fixed).", 0)
        self.assertIn("Day not yet set up — due today (for you to place when building the day): Daily anchors: "
                      "Feed the fish", text)
        self.assertNotIn("The app set up the day", text)

    def test_the_wrapper_has_no_set_up_line_when_nothing_is_due(self):
        text = agent_demo._wrapper(self.manager(), "", 0)
        self.assertNotIn("Day not yet set up", text)


class TestTheCarryOver(DemoCase):
    """The first turn of a day brings a few durable lessons from the last days, and nothing else."""

    def undone(self, n: int, days_ago: int = 1) -> None:
        from thirties_core.verbs.journal import ensure_schema
        ensure_schema(self.sched.state_db)
        when = at("09:00", -days_ago).astimezone(timezone.utc).isoformat()
        with self.sched.state_db._get_connection() as conn:
            conn.execute("INSERT INTO verb_calls (undo_id, at, verb, args, origin, ok, summary, message) "
                         "VALUES (?, ?, 'place', '{}', 'assistant', 1, ?, ?)",
                         (f"u_c{n}", when, f"moved the jar task {n}", f"move jar task {n}"))
            conn.execute("INSERT INTO corrections (at, undo_id, item_id, kind, via, field, assistant_set, user_set) "
                         "VALUES (?, ?, ?, 'undo', 'undo', '', '', '')", (when, f"u_c{n}", f"p:{n}"))

    def wrapper(self, last_end: str = "") -> str:
        if last_end:
            self.sched.state_db.set_sync_meta(agent_demo.LAST_END, last_end)
        return agent_demo._wrapper(self.manager(), "", 0)

    def test_the_first_turn_of_a_day_carries_recent_corrections_and_rules(self):
        from thirties_core.memory import ProfileStore
        self.undone(1)
        ProfileStore(self.sched.state_db).append("Approved rules", "- Evening rule: Keep the evening free (saved 2026-10-01)")
        text = self.wrapper()
        self.assertIn("## CARRY-OVER FROM RECENT DAYS", text)
        carried = text.split("## CARRY-OVER FROM RECENT DAYS\n")[1]
        self.assertIn("Evening rule: Keep the evening free", carried)
        self.assertIn("move jar task 1", carried)

    def test_it_is_capped_at_a_few_lines(self):
        for n in range(15):
            self.undone(n)
        carried = self.wrapper().split("## CARRY-OVER FROM RECENT DAYS\n")[1]
        self.assertLessEqual(len(carried.strip().splitlines()), agent_demo.CARRY_LINES)

    def test_older_corrections_stay_behind(self):
        self.undone(1, days_ago=6)
        self.assertNotIn("CARRY-OVER", self.wrapper())

    def test_nothing_to_carry_means_no_section(self):
        self.assertNotIn("CARRY-OVER", self.wrapper())

    def test_a_later_turn_the_same_day_carries_nothing(self):
        self.undone(1)
        text = self.wrapper(last_end=at("08:30").astimezone(timezone.utc).isoformat())
        self.assertNotIn("CARRY-OVER", text)

    def test_a_turn_from_yesterday_still_counts_as_the_first_of_today(self):
        self.undone(1)
        text = self.wrapper(last_end=at("20:30", -1).astimezone(timezone.utc).isoformat())
        self.assertIn("CARRY-OVER", text)


class TestTheJobNote(unittest.TestCase):
    NOTE = (workspace.HERE / "job_note.md").read_text()

    def test_the_blueprint_comes_before_the_tools(self):
        self.assertLess(self.NOTE.index("blueprint/"), self.NOTE.index("## The tools"))
        self.assertIn("Never guess", self.NOTE)

    def test_it_says_to_report_plainly_and_not_edit_when_only_asked_why(self):
        self.assertIn("Don't walk back an accurate diagnosis", " ".join(self.NOTE.split()))
        self.assertIn("asks for an explanation, not a change", self.NOTE)

    def test_it_names_the_schedule_look_and_the_list_source_words(self):
        for words in ('"scope":"schedule"', "If there's time", "`source`", "`relation`", "`direct`", "`session`",
                      "Writing to `from-agent/` needs no asking"):
            self.assertIn(words, self.NOTE)

    def test_it_stays_short(self):
        self.assertLess(len(self.NOTE.splitlines()), 90)

    def test_it_guides_multiline_lists(self):
        self.assertIn("one per line", self.NOTE.replace("each item on its own line", "one per line"))
        self.assertIn("comma-separated", self.NOTE)

    def test_it_guides_replan_to_check_unmarked_earlier_items(self):
        self.assertIn("unmarked earlier items", self.NOTE)


class TestTheWorkspace(DemoCase):

    def test_the_job_note_and_the_one_command_are_put_in_place(self):
        ws = workspace.prepare()
        self.assertTrue((ws / "bin" / "thirties-tool").is_file())
        self.assertFalse((ws / "bin" / "thirties-write").exists())
        self.assertEqual((ws / "job-note.md").read_text(), (workspace.HERE / "job_note.md").read_text())
        note = (ws / "job-note.md").read_text()
        self.assertIn("bin/thirties-tool", note)
        self.assertNotIn("thirties-write", note)

    def test_an_older_write_command_is_removed(self):
        ws = workspace.prepare()
        old = ws / "bin" / "thirties-write"
        old.write_text("old")
        workspace.prepare()
        self.assertFalse(old.exists())

    def test_the_command_reaches_the_app_through_the_socket(self):
        ws = workspace.prepare()
        c = calls.make_calls(self.manager())
        sock = Path(temp_dir("thirties_sock_")) / "app.sock"
        with ToolBridge(sock, lambda name, args: calls.call(c, False, name, args)):
            env = {**os.environ, "THIRTIES_SOCKET": str(sock)}
            bare = subprocess.run(["python3", "-I", str(ws / "bin" / "thirties-tool")], capture_output=True,
                                  text=True, timeout=60, env=env)
            ran = subprocess.run(["python3", "-I", str(ws / "bin" / "thirties-tool"), "find",
                                  json.dumps({"text": "spoke wrench"})], capture_output=True, text=True,
                                 timeout=60, env=env)
            bad = subprocess.run(["python3", "-I", str(ws / "bin" / "thirties-tool"), "look", "{not json"],
                                 capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(bare.returncode, 0, bare.stderr)
        self.assertIn("lists", bare.stdout)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(len(json.loads(ran.stdout)["data"]["items"]), 1)
        self.assertNotEqual(bad.returncode, 0)


class TestSilentDirective(DemoCase):

    def test_run_directive_silently_keeps_chat_history_unchanged(self):
        mgr = self.manager()
        mgr.brain.messages.append({"role": "user", "content": "Morning"})
        mgr.brain.messages.append({"role": "assistant", "content": "Ready."})
        before = list(mgr.brain.messages)
        seen = {}

        def fake_run(ws, prompt, day, profile, model, effort, timeout):
            seen["prompt"] = prompt
            return TurnResult(True, reply='Scheduled "Oil the hinges" for 11:30 AM.')

        with patch.object(agent_demo, "for_manager", return_value=True), \
                patch.object(claude, "run", side_effect=fake_run):
            ok, reply = mgr.run_directive('Schedule "Oil the hinges".')
        self.assertTrue(ok)
        self.assertEqual(reply, 'Scheduled "Oil the hinges" for 11:30 AM.')
        self.assertIn("Direct UI action (silent mode", seen["prompt"])
        self.assertEqual(mgr.brain.messages, before)

    def test_run_directive_on_frontier_leaves_chat_history_untouched(self):
        mgr = self.manager()
        mgr.brain.messages.append({"role": "user", "content": "Hi"})
        before = list(mgr.brain.messages)

        def fake_respond(text):
            mgr.brain.messages.append({"role": "user", "content": text})
            mgr.brain.messages.append({"role": "assistant", "content": "Placed at 1:00 PM."})
            return "Placed at 1:00 PM."

        with patch.object(agent_demo, "for_manager", return_value=False), \
                patch.object(mgr.brain, "respond", side_effect=fake_respond):
            ok, reply = mgr.run_directive('Schedule "Repot the fern".')
        self.assertTrue(ok)
        self.assertEqual(reply, "Placed at 1:00 PM.")
        self.assertEqual(mgr.brain.messages, before)

    def test_run_directive_morning_build_marks_day_planned_silently(self):
        from thirties_core import morning

        mgr = self.manager()
        self.assertFalse(morning.is_done(mgr.scheduler.state_db, mgr.day_plan.target_date))
        mgr.brain.messages.append({"role": "user", "content": "test turn"})
        before = list(mgr.brain.messages)

        def fake_respond(text):
            mgr.brain.messages.append({"role": "user", "content": text})
            mgr.brain.messages.append({"role": "assistant", "content": "Today's plan is ready."})
            return "Today's plan is ready."

        with patch.object(agent_demo, "for_manager", return_value=False), \
                patch.object(mgr.brain, "respond", side_effect=fake_respond):
            ok, reply = mgr.run_directive("Build today's schedule.", morning_build=True)
        self.assertTrue(ok)
        self.assertEqual(reply, "Today's plan is ready.")
        self.assertTrue(morning.is_done(mgr.scheduler.state_db, mgr.day_plan.target_date))
        self.assertEqual(mgr.brain.messages, before)

    def test_run_directive_promote_if_time_moves_line_out_of_heading_when_placed(self):
        from thirties_core import if_time
        mgr = self.manager()
        self.api.notes["n_today"] = {"id": "n_today", "title": "Today", "parent_id": "nb1",
                                     "body": "## If there's time\n- [ ] Oil the hinges\n"}
        ListCatalog(self.sched.state_db).set_role("n_today", "today", title="Today")
        mgr.reload_backlog()

        def fake_place(text):
            mgr.tools.execute("add_event", {
                "title": "Oil the hinges", "start": "11:30 AM", "duration": "30 minutes", "category": "task",
            })
            return "Placed."

        with patch.object(agent_demo, "for_manager", return_value=False), \
                patch.object(mgr.brain, "respond", side_effect=fake_place):
            ok, _ = mgr.run_directive('Schedule "Oil the hinges".', promote_if_time="Oil the hinges")
        self.assertTrue(ok)
        self.assertEqual(if_time.items(self.api.notes["n_today"]), [])
        self.assertIn("- [ ] Oil the hinges", self.api.notes["n_today"]["body"])

    def test_run_directive_promote_if_time_keeps_line_when_not_placed(self):
        from thirties_core import if_time
        mgr = self.manager()
        self.api.notes["n_today"] = {"id": "n_today", "title": "Today", "parent_id": "nb1",
                                     "body": "## If there's time\n- [ ] Oil the hinges\n"}
        ListCatalog(self.sched.state_db).set_role("n_today", "today", title="Today")
        mgr.reload_backlog()

        with patch.object(agent_demo, "for_manager", return_value=False), \
                patch.object(mgr.brain, "respond", return_value="No slot found."):
            ok, _ = mgr.run_directive('Schedule "Oil the hinges".', promote_if_time="Oil the hinges")
        self.assertTrue(ok)
        self.assertEqual(if_time.items(self.api.notes["n_today"]), ["Oil the hinges"])


if __name__ == "__main__":
    unittest.main()
