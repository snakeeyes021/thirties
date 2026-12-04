"""The regular assistant on the 21 verbs: the compact context, the turn loop, the private read, the one neutral
send-back, undo ids for the chat, and the nightly digest. Invented data throughout."""

import hashlib
import json
import unittest

from tests.fixtures import at
from tests.test_routines import RoutineCase
from thirties_core.astronomy import set_debug_time


class ScriptedEngine:
    """Each model call takes the next scripted answer; every call's messages are kept. ``helper``: calls without
    tools (the small helper call) get an empty answer."""

    def __init__(self, *rounds, helper=True):
        self.rounds, self.seen, self.helper = list(rounds), [], helper

    def chat(self, messages=None, tools=None, **_):
        if tools is None and self.helper:
            return {"content": ""}
        self.seen.append(list(messages))
        return dict(self.rounds.pop(0)) if self.rounds else {"role": "assistant", "content": "Okay."}


def call(name, content="", **args):
    return {"role": "assistant", "content": content,
            "tool_calls": [{"id": "c1", "name": name, "arguments": args}]}


def reply(text):
    return {"role": "assistant", "content": text, "tool_calls": []}


def db_hash(tools):
    return hashlib.sha256(tools.scheduler.state_db.db_path.read_bytes()).hexdigest()


class BrainCase(RoutineCase):
    def setUp(self):
        super().setUp()
        set_debug_time(at("10:00"))
        self.write_ok = self.sched.config.joplin.allow_write = True

    def brain(self, *rounds):
        from thirties_core.brains.frontier import FrontierBrain
        self.engine = ScriptedEngine(*rounds)
        return FrontierBrain(self.t, self.engine)

    def spans(self, title):
        return [s for s in self.t.day_plan.spans if s.title == title]


class TestContext(BrainCase):
    def test_sections_are_stable_first_and_the_prompt_is_verbatim(self):
        from thirties_core.brains import context
        self.t.services.profile.set_section("Approved rules", "- Ask before moving evening items (saved 2026-11-20)")
        self.t.services.profile.set_section("What I've learned", "Prefers short replies.")
        self.t.services.memory.add("Garden hose is in the shed")
        self.t.execute("add_event", {"title": "Fold laundry", "start": "3:30 PM", "duration": "30 minutes"})
        text, turns = context.build(self.t, at("10:00"), "move the laundry")
        self.assertTrue(text.startswith(context.load_prompt()))
        order = [text.index(h) for h in ("## THEIR RULES", "## THEIR WAYS", "## NOW", "## THE DAY")]
        self.assertEqual(order, sorted(order))
        self.assertIn("Ask before moving evening items", text)
        self.assertIn("Prefers short replies.", text)
        self.assertIn("Garden hose is in the shed", text)
        self.assertIn("Fold laundry", text)
        self.assertIn("-- after now (10:00) --", text)
        self.assertIn("[flex]", text)
        self.assertEqual(turns, [])

    def test_building_context_never_writes(self):
        from thirties_core.brains import context
        self.t.execute("add_event", {"title": "Fold laundry", "start": "3:30 PM", "duration": "30 minutes"})
        context.build(self.t, at("10:00"), "hello")  # the first call may create the journal's own tables
        before = db_hash(self.t)
        spans = [(s.id, s.start_dt, s.end_dt) for s in self.t.day_plan.spans]
        context.build(self.t, at("10:00"), "hello again")
        self.assertEqual(db_hash(self.t), before)
        self.assertEqual([(s.id, s.start_dt, s.end_dt) for s in self.t.day_plan.spans], spans)

    def test_old_turns_lose_their_drafts_and_the_turn_under_way_keeps_its_calls(self):
        from thirties_core.brains import context
        msgs = [{"role": "system", "content": "x"},
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "draft", "hidden": True, "tool_calls": [{"id": "a", "name": "look"}]},
                {"role": "tool", "name": "look", "content": "{}", "tool_call_id": "a"},
                {"role": "assistant", "content": "Hello."},
                {"role": "user", "content": "now what"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "b", "name": "look"}]},
                {"role": "tool", "name": "look", "content": "{\"ok\": true}", "tool_call_id": "b", "arguments": {}}]
        turns = context.chat_turns(msgs)
        self.assertEqual([m["role"] for m in turns], ["user", "assistant", "user", "assistant", "tool"])
        self.assertNotIn("arguments", turns[-1])


class TestTurn(BrainCase):
    def test_a_write_runs_as_its_verb_and_the_reply_carries_the_undo_id(self):
        brain = self.brain(
            call("place", "<read>They told me a plan; it is a request.</read>", title="Fold laundry", start="15:30",
                 minutes=30, overlap="leave"),
            reply("Fold laundry is on at 3:30."))
        out = brain.respond("add fold laundry at 3:30")
        self.assertEqual(out, "Fold laundry is on at 3:30.")
        self.assertEqual(len(self.spans("Fold laundry")), 1)  # the plan the app holds was read again
        reports = brain.last_reports
        self.assertTrue(reports[0]["ok"], reports)
        self.assertTrue(reports[0]["undo_id"].startswith("u_"))
        self.assertEqual(brain.last_undo_ids, [reports[0]["undo_id"]])
        final = [m for m in brain.messages if m.get("role") == "assistant" and not m.get("hidden")][-1]
        self.assertEqual(final["undo_ids"], brain.last_undo_ids)
        # the report was fed back to the model as the tool's result, and the read stayed out of what is shown
        tool = [m for m in brain.messages if m.get("role") == "tool"][0]
        self.assertEqual(json.loads(tool["content"])["undo_id"], reports[0]["undo_id"])
        reads = [m.get("thought_read") for m in brain.messages if m.get("thought_read")]
        self.assertTrue(reads and "request" in reads[0])
        self.assertNotIn("<read>", json.dumps([m["content"] for m in brain.messages[1:]]))
        # the second round saw the first round's report
        self.assertIn("undo_id", json.dumps(self.engine.seen[1]))

    def test_the_undo_is_one_call_away(self):
        from thirties_core import verbs
        brain = self.brain(call("place", title="Fold laundry", start="15:30", minutes=30, overlap="leave"),
                           reply("Added."))
        brain.respond("add fold laundry at 3:30")
        ctx = brain._verb_context()
        ctx.origin = "user_command"
        report = verbs.run("undo", {"id": brain.last_undo_ids[0]}, ctx)
        self.assertTrue(report["ok"], report)
        brain._after_write()
        self.assertEqual(self.spans("Fold laundry"), [])

    def test_a_reply_that_claims_a_change_no_report_shows_is_sent_back_once_and_never_edited(self):
        self.t.execute("add_event", {"title": "Water garden", "start": "3:00 PM", "duration": "30 minutes"})
        brain = self.brain(reply("I moved Water garden to 4:00."), reply("I haven't moved anything yet."))
        out = brain.respond("move the garden later")
        self.assertEqual(out, "I haven't moved anything yet.")
        checks = [m for m in brain.messages if str(m.get("content", "")).startswith(brain.CHECK_PREFIX)]
        self.assertEqual(len(checks), 1)
        self.assertIn("Water garden was moved", checks[0]["content"])
        self.assertEqual(len(self.engine.seen), 2)

    def test_a_reply_that_repeats_the_same_claim_is_kept_as_written(self):
        self.t.execute("add_event", {"title": "Water garden", "start": "3:00 PM", "duration": "30 minutes"})
        brain = self.brain(reply("I moved Water garden to 4:00."), reply("I moved Water garden to 4:00."))
        self.assertEqual(brain.respond("move the garden later"), "I moved Water garden to 4:00.")
        self.assertEqual(len(self.engine.seen), 2)  # asked once, never twice

    def test_an_offer_or_a_plan_is_no_claim(self):
        self.t.execute("add_event", {"title": "Water garden", "start": "3:00 PM", "duration": "30 minutes"})
        brain = self.brain(reply("Option: Water garden at 4:00 (confirm?)."))
        self.assertEqual(brain.respond("when should I water?"), "Option: Water garden at 4:00 (confirm?).")
        self.assertEqual(len(self.engine.seen), 1)  # nothing sent back

    def test_a_clash_the_reply_leaves_out_is_handed_back_once(self):
        self.t.execute("add_event", {"title": "Water garden", "start": "3:00 PM", "duration": "30 minutes"})
        brain = self.brain(
            call("place", title="Fold laundry", start="15:00", minutes=30, overlap="leave"),
            reply("Added the item."),
            reply("Added it; it clashes with Water garden."))
        out = brain.respond("add fold laundry at 3")
        self.assertEqual(out, "Added it; it clashes with Water garden.")
        checks = [m["content"] for m in brain.messages if str(m.get("content", "")).startswith(brain.CHECK_PREFIX)]
        self.assertEqual(len(checks), 1)
        self.assertIn("clash", checks[0])

    def test_empty_reply_is_asked_again(self):
        brain = self.brain(reply(""), reply("Here."))
        self.assertEqual(brain.respond("hello"), "Here.")

    def test_quiet_is_passed_through_and_the_system_prompt_has_no_zombie_flags(self):
        brain = self.brain(reply("[quiet]"))
        self.assertEqual(brain.respond("(moment)"), "[quiet]")
        system = brain.messages[0]["content"]
        self.assertIn("## THEIR RULES" if "Ask before" in system else "## NOW", system)
        self.assertIn("CALL place", system)  # the text transport gets the menu
        self.assertNotIn("RULES\n1. Change the schedule", system)

    def test_a_read_only_lookup_gets_a_follow_up_round(self):
        brain = self.brain(call("look", scope="plan"), reply("Nothing much on."))
        self.assertEqual(brain.respond("what's on?"), "Nothing much on.")
        self.assertEqual(brain.last_undo_ids, [])


class TestDigest(BrainCase):
    def test_the_notebook_is_rewritten_and_journaled_as_the_apps_own(self):
        from thirties_core.brains import digest
        brain = self.brain(call("place", title="Fold laundry", start="15:30", minutes=30, overlap="leave"),
                           reply("Added."))
        brain.respond("add fold laundry at 3:30")
        engine = ScriptedEngine(reply("Likes short replies.\nPrefers laundry in the afternoon."), helper=False)
        out = digest.run_nightly_digest(self.t, engine, at("23:30"))
        self.assertTrue(out["ok"], out)
        self.assertIn("Prefers laundry in the afternoon.", self.t.services.profile.sections()["What I've learned"])
        with self.sched.state_db._get_connection() as conn:
            row = conn.execute("SELECT origin, verb FROM verb_calls WHERE verb = 'memory'").fetchone()
        self.assertEqual((row["origin"], row["verb"]), ("app", "memory"))
        self.assertIn("Fold laundry", engine.seen[0][1]["content"])
        again = digest.run_nightly_digest(self.t, ScriptedEngine(reply("x"), helper=False), at("23:40"))
        self.assertFalse(again["ok"])  # once a day

    def test_nothing_happened_nothing_written(self):
        from thirties_core.brains import digest
        out = digest.run_nightly_digest(self.t, ScriptedEngine(reply("x"), helper=False), at("23:30"))
        self.assertEqual(out.get("skipped"), "nothing happened today")


if __name__ == "__main__":
    unittest.main()
