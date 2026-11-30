"""Unit tests for ConversationManager and the FrontierBrain turn loop."""

from tests.fixtures import temp_dir
import unittest

from tests.fixtures import DAY, TZ, at, event, line_with, make_scheduler, morning_sent, occupant
from thirties_core.astronomy import get_current_time, set_debug_time
from thirties_core.conversation import ConversationManager
from thirties_core.inference import MockInferenceEngine, parse_model_directives
from thirties_core.models import TaskItem


def reply(text: str) -> dict:
    """A model response as a text transport would deliver it."""
    content, calls = parse_model_directives(text)
    return {"role": "assistant", "content": content, "tool_calls": calls}


class ConversationTestCase(unittest.TestCase):

    def setUp(self) -> None:
        set_debug_time(at("09:00"))
        self.addCleanup(set_debug_time, None)
        self.engine = MockInferenceEngine()
        self.manager = self.make_manager()

    def make_manager(self, events=None, tasks=None, notes=None) -> ConversationManager:
        sched = make_scheduler(events)
        morning_sent(sched.state_db)  # these turns are ordinary ones: the morning's own reply is tested on its own
        plan, pending = sched.build_day_plan(DAY)
        return ConversationManager(plan, tasks or [], pending, sched, inference_engine=self.engine, active_notes=notes or [])

    def work_id(self) -> str:
        return next(s.id for s in self.manager.day_plan.spans if s.title == "Work")


class TestSystemPrompt(ConversationTestCase):

    def test_prompt_has_schedule_in_clock_time_and_no_block_math(self) -> None:
        prompt = self.manager.messages[0]["content"]
        line_with(prompt, "Thursday, October 15, 2026", "9:00 AM")
        self.assertIn("8:30 AM – 4:00 PM: Work", prompt)
        self.assertIn(f"id={self.work_id()}", prompt)
        self.assertIn("Free time remaining: 4:00 PM – 11:00 PM", prompt)
        self.assertIn("CALL add_event", prompt)
        self.assertNotIn("Block 1", prompt)
        self.assertNotIn("2 blocks = 1 hour", prompt)

    def test_prompt_for_another_day(self) -> None:
        set_debug_time(at("09:00", 3))
        prompt = self.manager.brain.build_system_prompt()
        line_with(prompt, "not today", "Sunday, October 18")
        self.assertIn("Free time: 7:00 AM", prompt)

    def test_prompt_is_refreshed_every_turn(self) -> None:
        self.manager.execute_tool("update_event", {"event": "Work", "end": "4:30 PM"})
        self.manager.send_user_message("thanks")
        self.assertIn("8:30 AM – 4:30 PM: Work", self.manager.messages[0]["content"])

    def test_unconfirmed_invites_listed(self) -> None:
        manager = self.make_manager(events=[event("dinner", "19:00", "21:00", "Team dinner", invite=True)])
        line_with(manager.messages[0]["content"], "Team dinner", "7:00 PM", "9:00 PM", "id=cal:dinner")

    def test_backlog_presentation(self) -> None:
        tasks = [
            TaskItem(id="t_def", source_notebook="1. Tasks > Taxes", title="File 2025 Tax Return", deferred_count=4),
            TaskItem(id="t_creat", source_notebook="3. Work > Design", title="Draft the brochure cover",
                     parent_note_title="Current Jobs", parent_note_id="note_jobs", deferred_count=1),
        ]
        notes = [
            {"id": "note_jobs", "source_notebook": "3. Work > Design", "title": "Current Jobs",
             "body": "- [ ] Draft the brochure cover", "is_todo": False, "todo_completed": 0},
            {"id": "note_shop", "source_notebook": "1. Tasks", "title": "Shopping List",
             "body": "- [ ] Dish soap", "is_todo": True, "todo_completed": 0},
        ]
        prompt = self.make_manager(tasks=tasks, notes=notes).messages[0]["content"]
        self.assertIn("[CHRONIC DEFERRAL: 4x]", prompt)
        self.assertIn("=== NOTEBOOK: 3. Work > Design ===", prompt)
        self.assertIn("Reference / Purchasing Wishlist", prompt)
        self.assertIn("Draft the brochure cover", prompt)


class TestTurnLoop(ConversationTestCase):

    def test_tool_calls_execute_and_reply_is_shown(self) -> None:
        self.engine.set_next_response(reply(f'Got it.\nCALL update_event {{"event": "{self.work_id()}", "end": "4:30 PM"}}'))
        self.assertEqual(self.manager.send_user_message("work went til 4:30"), "Got it.")
        self.assertEqual(occupant(self.manager.day_plan, "16:00"), "Work")
        self.assertEqual(len(self.engine.call_history), 1)  # no follow-up needed

    def test_read_only_tool_gets_a_follow_up_with_results(self) -> None:
        self.engine.set_next_response(reply('CALL find_open_time {"duration": "2 hours"}'))
        self.engine.set_next_response(reply("You're free from 4 to 11 PM."))
        self.assertEqual(self.manager.send_user_message("when am I free?"), "You're free from 4 to 11 PM.")
        follow_up_messages = self.engine.call_history[1]
        self.assertTrue(any(m.get("role") == "tool" and "Free:" in m["content"] for m in follow_up_messages))

    def test_not_done_gets_a_follow_up(self) -> None:
        self.manager = self.make_manager(events=[event("dentist", "15:00", "16:00", "Dentist")])
        self.engine.set_next_response(reply('Done!\nCALL add_event {"title": "Gym", "start": "2:30 PM", "end": "4:00 PM"}'))
        self.engine.set_next_response(reply("The dentist is at 3, so I can only fit 2:30 to 3. Want that?"))
        out = self.manager.send_user_message("gym 2:30 to 4")
        self.assertIn("only fit", out)
        self.assertNotIn("Gym", [s.title for s in self.manager.day_plan.spans])

    def test_stale_draft_is_not_shown_after_a_refusal(self) -> None:
        self.manager = self.make_manager(events=[event("dentist", "15:00", "16:00", "Dentist")])
        self.engine.set_next_response(reply('All set!\nCALL add_event {"title": "Gym", "start": "3:00 PM", "duration": "1 hour"}'))
        self.engine.set_next_response(reply(""))
        self.engine.set_next_response(reply("The dentist is at 3, so the gym can't go then. How about 4?"))
        out = self.manager.send_user_message("gym at 3")
        self.assertNotIn("All set", out)  # the draft was written before the refusal
        self.assertEqual(out, "The dentist is at 3, so the gym can't go then. How about 4?")
        self.assertIn("didn't write a reply", self.engine.call_history[-1][-1]["content"])

    def test_claim_without_calls_triggers_one_correction(self) -> None:
        self.engine.set_next_response(reply("I've scheduled your walk."))
        self.engine.set_next_response(reply('CALL add_event {"title": "Walk", "start": "5:00 PM", "duration": "30 min"}'))
        self.engine.set_next_response(reply("Walk is on for 5 PM."))
        out = self.manager.send_user_message("walk at 5")
        self.assertEqual(occupant(self.manager.day_plan, "17:00"), "Walk")
        self.assertIn("[System check", self.engine.call_history[1][-1]["content"])
        self.assertEqual(out, "Walk is on for 5 PM.")

    def test_persistent_false_claim_is_not_shown_to_user(self) -> None:
        for _ in range(3):  # the claim, its correction round, and the fresh reply asked for: all false
            self.engine.set_next_response(reply("I've scheduled your walk."))
        out = self.manager.send_user_message("walk at 5")
        self.assertIn("wasn't able to change", out)

    def test_changes_to_other_days_are_not_mistaken_for_no_change(self) -> None:
        self.engine.set_next_response(reply("I've added the bookshelf move tomorrow at 9.\n"
                                            'CALL add_event {"title": "Move bookshelf", "start": "9:00 AM", "duration": "1 hour", "day": "tomorrow", "because": "bookshelf tomorrow at 9"}'))
        out = self.manager.send_user_message("bookshelf tomorrow at 9")
        self.assertEqual(out, "I've added the bookshelf move tomorrow at 9.")

    def test_suggestion_without_changes_passes_through(self) -> None:
        self.engine.set_next_response(reply("How about composing from 5 to 7?"))
        out = self.manager.send_user_message("what should I do tonight?")
        self.assertEqual(out, "How about composing from 5 to 7?")
        self.assertEqual(len(self.engine.call_history), 1)

    def test_empty_reply_falls_back_to_tool_result(self) -> None:
        self.engine.set_next_response(reply('CALL remove_event {"event": "Work"}'))
        self.engine.set_next_response(reply(""))
        self.engine.set_next_response(reply(""))
        out = self.manager.send_user_message("day off")
        self.assertEqual(out, "Done.")  # never raw tool output, never "Understood."
        self.assertIsNone(occupant(self.manager.day_plan, "10:00"))

    def test_work_only_changes_when_the_user_talks_about_it(self) -> None:
        # 10-27: placing the studio opening moved Work to 10:30, though the user never mentioned Work
        self.engine.set_next_response(reply('CALL update_event {"event": "Work", "start": "10:30 AM"}'))
        self.engine.set_next_response(reply("Your routine is on at 9:30."))
        self.manager.send_user_message("put my studio opening on at 9:30")
        work = next(s for s in self.manager.day_plan.spans if s.title == "Work")
        self.assertEqual(work.start_dt.strftime("%H:%M"), "08:30")
        tool = next(m for m in self.manager.messages if m.get("role") == "tool")
        line_with(tool["content"], "Work", "user")  # refused: work moves only when the user says so
        self.engine.set_next_response(reply('CALL update_event {"event": "Work", "end": "3:55 PM"}'))
        self.engine.set_next_response(reply("Noted."))
        self.manager.send_user_message("done with work for the day")  # 10-28: that one is right
        work = next(s for s in self.manager.day_plan.spans if s.title == "Work")
        self.assertEqual(work.end_dt.strftime("%H:%M"), "15:55")
        self.assertIsNone(self.manager.tools.user_message)  # a drag in the Day page later isn't judged by it

    def test_a_claimed_outcome_without_log_outcome_is_asked_again(self) -> None:
        # 10-30 sim: "I've logged that session as done", with nothing logged; the notices nagged about it later
        self.manager.execute_tool("add_event", {"title": "Acme piece", "start": "9:00 AM", "duration": "1 hour"})
        self.engine.set_next_response(reply("I've logged that session on the Acme brochure as done!"))
        self.engine.set_next_response(reply('CALL log_outcome {"event": "Acme piece", "status": "done"}'))
        self.engine.set_next_response(reply("Logged the Acme brochure as done."))
        self.manager.send_user_message("had a session on the Acme piece")
        notes = [m["content"] for m in self.manager.brain.messages if m.get("role") == "user"]
        self.assertTrue(any("no log_outcome went through" in n for n in notes), notes)
        self.assertEqual(self.manager.tools.outcomes_logged, 1)

    def test_saying_something_is_not_marked_done_is_no_claim(self) -> None:
        self.manager.execute_tool("add_event", {"title": "Sanding", "start": "9:00 AM", "duration": "1 hour"})
        text = "Sanding isn't actually marked done: it's still waiting to hear how it went. Did it happen?"
        self.engine.set_next_response(reply(text))
        self.assertEqual(self.manager.send_user_message("why does sanding look finished?"), text)
        self.assertEqual(len(self.engine.call_history), 1)  # no second round to "correct" it
        for said in ("Nothing is recorded as done so far.", "It hasn't been logged as finished."):
            self.assertFalse(self.manager.brain._claims_outcome(said), said)
        for said in ("No problem — I've marked it done.", "No problem, I've marked Sanding done.",
                     "Not bad! Marked Sanding as finished."):
            self.assertTrue(self.manager.brain._claims_outcome(said), said)  # a "no" elsewhere isn't a denial

    def test_reply_narrating_the_conversation_is_asked_again(self) -> None:
        self.engine.set_next_response(reply("Notice that the previous turn ran the tools. Let's check rule 9."))
        self.engine.set_next_response(reply("You're free all afternoon."))
        out = self.manager.send_user_message("am I free later?")
        self.assertEqual(out, "You're free all afternoon.")

    def test_a_list_with_a_phone_call_in_it_is_kept(self) -> None:
        text = "Pressing today:\n- Call the plumber\n- Call the library about the fine\n\nWant those after lunch?"
        self.engine.set_next_response(reply(text))
        self.assertEqual(self.manager.send_user_message("anything urgent today?"),  # 10-21: the list vanished
                         text.replace("\n- ", "\n"))  # kept, as plain lines (11-05: never "- " bullets)

    def test_a_reply_claiming_a_failed_change_is_corrected(self) -> None:
        self.engine.responses = [reply('CALL log_outcome {"event": "Work", "status": "skipped"}'),
                                 reply("All set, noted!"),
                                 reply("I couldn't record that: Work isn't tracked that way.")]
        out = self.manager.send_user_message("skipped work today")  # 10-24: three refusals, then "All set"
        self.assertEqual(out, "I couldn't record that: Work isn't tracked that way.")
        self.engine.responses = [reply('CALL log_outcome {"event": "Work", "status": "skipped"}'),
                                 reply("All set, noted!"), reply("All set!")]
        out = self.manager.send_user_message("done with nope")
        self.assertEqual(out, "Work isn't marked done yet; I couldn't mark it.")  # said in place of the claim
        self.assertNotIn("NOT_DONE", out)

    def test_a_refusal_the_model_got_around_isnt_reported(self) -> None:
        self.engine.responses = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"name": "log_outcome", "arguments": {"event": "Nope", "status": "done"}},
                {"name": "add_event", "arguments": {"title": "Break", "start": "3:15 PM", "duration": "15 min"}}]},
            reply("Moved your break to 3:15.")]
        self.assertEqual(self.manager.send_user_message("break at 3:15 instead"), "Moved your break to 3:15.")

    def test_call_written_mid_sentence_still_runs(self) -> None:
        self.engine.set_next_response(reply('Moving it now.CALL add_event {"title": "Walk", "start": "5:00 PM", "duration": "30 min"}'))
        self.engine.set_next_response(reply("Walk is at 5."))
        out = self.manager.send_user_message("walk at 5")
        self.assertEqual(occupant(self.manager.day_plan, "17:00"), "Walk")
        self.assertNotIn("CALL", out)

    def test_the_chat_shows_one_reply_per_turn(self) -> None:
        self.engine.responses = [
            {"role": "assistant", "content": "Let me check your day.",
             "tool_calls": [{"name": "list_schedule", "arguments": {}}]},
            reply("Wait, looking at the transcript, the user asked about tonight."),
            reply("You're free from 4:00 until 11:00."),
        ]
        out = self.manager.send_user_message("am I free tonight?")
        self.assertEqual(out, "You're free from 4:00 until 11:00.")
        self.assertEqual([m["content"] for m in self.manager.history()],
                         ["am I free tonight?", "You're free from 4:00 until 11:00."])  # no drafts, no notes to itself

    def test_minutes_are_said_by_their_block_unless_real_or_asked(self) -> None:
        self.engine.responses = [reply("Sunset is at 6:28 tonight."), reply("Sunset is at 6:28 tonight.")]
        self.assertEqual(self.manager.send_user_message("when's sunset?"), "Sunset is in the 6:00 block tonight.")
        self.assertEqual(self.manager.send_user_message("what's the exact time of sunset?"), "Sunset is at 6:28 tonight.")
        self.engine.responses = [reply("Your break is in the 10:45 block.")]
        self.assertEqual(self.manager.send_user_message("when's my break?"),
                         "Your break is in the 10:30 block.")  # the block it's in, never the next one
        self.engine.responses = [reply("Got it: your break is at 3:15, not 3:00.")]
        self.assertEqual(self.manager.send_user_message("my break is 3:15, not 3:00, adherence is tracked"),
                         "Got it: your break is at 3:15, not 3:00.")  # their own time is a fact, said as is
        self.engine.responses = [reply('CALL add_event {"title": "Uber to the airport", "start": "12:15 PM", '
                                       '"duration": "30 min"}'),
                                 reply("Your Uber is at 12:15, in the 12:00 block. Packing at 11:45 fits.")]
        self.assertEqual(self.manager.send_user_message("my Uber to the airport is at 12:15"),
                         "Your Uber is at 12:15, in the 12:00 block. Packing in the 11:30 block fits.")  # 10-23
        uber = next(s for s in self.manager.day_plan.spans if s.title == "Uber to the airport")
        self.assertEqual(uber.start_dt, at("12:15"))  # a ride at the time the user gave is fixed: it keeps it

    def test_rounds_are_capped(self) -> None:
        for _ in range(5):
            self.engine.set_next_response(reply("CALL list_schedule"))
        self.manager.send_user_message("show me")
        self.assertEqual(len(self.engine.call_history), 4)  # three rounds, then one ask for the missing reply


class TestPersistence(ConversationTestCase):

    def test_turns_survive_a_new_manager(self) -> None:
        sched = make_scheduler()
        plan, pending = sched.build_day_plan(DAY)
        engine = MockInferenceEngine([reply("Sure thing.")])
        first = ConversationManager(plan, [], pending, sched, inference_engine=engine, active_notes=[])
        first.send_user_message("plan my evening")
        again = ConversationManager(sched.build_day_plan(DAY)[0], [], [], sched, inference_engine=engine, active_notes=[])
        self.assertEqual(again.history(), [{"role": "user", "content": "plan my evening"},
                                           {"role": "assistant", "content": "Sure thing."}])

    def test_an_opening_greeting_is_kept_and_seen_by_the_model(self) -> None:
        sched = make_scheduler()
        engine = MockInferenceEngine([reply("Got it, you're going.")])
        first = ConversationManager(sched.build_day_plan(DAY)[0], [], [], sched, inference_engine=engine, active_notes=[])
        first.add_assistant_message("You have an unconfirmed event: 'Dinner'. Are you attending?")
        first.send_user_message("yes")
        self.assertIn("Are you attending?", str(engine.call_history[0]))
        again = ConversationManager(sched.build_day_plan(DAY)[0], [], [], sched, inference_engine=engine, active_notes=[])
        self.assertEqual([m["role"] for m in again.history()], ["assistant", "user", "assistant"])

    def test_refresh_follows_new_conversations_but_keeps_a_chosen_old_one(self) -> None:
        sched = make_scheduler()
        engine = MockInferenceEngine()
        desk = ConversationManager(sched.build_day_plan(DAY)[0], [], [], sched, inference_engine=engine, active_notes=[])
        desk.send_user_message("morning planning")
        morning = desk.conversation.id
        phone = ConversationManager(sched.build_day_plan(DAY)[0], [], [], sched, inference_engine=engine, active_notes=[])
        phone.new_conversation()
        phone.send_user_message("evening from the phone")
        desk.refresh()
        self.assertEqual(desk.history()[0]["content"], "evening from the phone")  # followed the new one
        desk.switch_conversation(morning)
        phone.send_user_message("more from the phone")
        desk.refresh()
        self.assertEqual(desk.conversation.id, morning)  # kept the deliberate choice


class TestSlashCommands(ConversationTestCase):

    def test_night_and_reset(self) -> None:
        self.assertIn("10:30 PM", self.manager.send_user_message("/night"))
        now = get_current_time(TZ)
        self.assertEqual((now.hour, now.minute), (22, 30))
        self.assertIn("cleared", self.manager.send_user_message("/reset"))
        self.assertEqual(self.engine.call_history, [])



class TestChoosingTheBrain(ConversationTestCase):

    def setUp(self) -> None:
        super().setUp()
        from unittest.mock import patch
        warm = patch.object(ConversationManager, "warm_in_background")  # don't load Gemma in unit tests
        warm.start()
        self.addCleanup(warm.stop)
        offered = patch.dict("os.environ", {"THIRTIES_OFFER_PIPELINE": ""})
        offered.start()
        self.addCleanup(offered.stop)

    def test_gemma_is_offered_with_no_switch_and_gemini_is_the_default(self) -> None:
        from thirties_core.brains import brain_choice, offered_brains
        from thirties_core.settings import Settings
        sched = self.manager.scheduler
        self.assertEqual(list(offered_brains(sched.config)), ["slm", "frontier"])
        self.assertEqual(brain_choice(sched.config, sched.state_db), "frontier")  # nothing chosen: Gemini
        self.assertIn("/brain gemma", self.manager.send_user_message("/brain"))
        Settings(sched.state_db).set("assistant.brain", "slm")  # a device that chose Gemma uses it
        self.assertEqual(brain_choice(sched.config, sched.state_db), "slm")
        sched.config.assistant.brain = "slm"
        self.assertEqual(brain_choice(sched.config), "slm")

    def test_the_parked_pipeline_only_behind_its_switch(self) -> None:
        from unittest.mock import patch
        from thirties_core.brains import offered_brains
        sched = self.manager.scheduler
        self.assertNotIn("pipeline", offered_brains(sched.config))
        self.assertIn("Unknown assistant", self.manager.send_user_message("/brain pipeline"))
        self.assertEqual(self.manager.brain_name, "frontier")
        with patch.dict("os.environ", {"THIRTIES_OFFER_PIPELINE": "1"}):
            self.assertIn("pipeline", offered_brains(sched.config))
        sched.config.assistant.offer_pipeline = True  # the switch in config
        self.assertIn("pipeline", offered_brains(sched.config))

    def test_switching_keeps_the_conversation_and_sticks_on_this_device(self) -> None:
        self.engine.set_next_response(reply("Morning!"))
        self.manager.send_user_message("hi")
        self.assertEqual(self.manager.brain_name, "frontier")
        out = self.manager.send_user_message("/brain gemma")
        self.assertIn("Gemma (on this device)", out)
        self.assertEqual(type(self.manager.brain).__name__, "SlmBrain")
        self.assertIn("hi", [m["content"] for m in self.manager.history()])
        # Another client on the same database (the Telegram bridge) follows on its next refresh.
        sched = self.manager.scheduler
        other = ConversationManager(self.manager.day_plan, [], [], sched, inference_engine=self.engine, active_notes=[])
        self.assertEqual(other.brain_name, "slm")
        from thirties_core.settings import Settings
        Settings(sched.state_db).set("assistant.brain", "frontier")
        other.refresh()
        self.assertEqual(type(other.brain).__name__, "FrontierBrain")
        self.assertIn("hi", [m["content"] for m in other.history()])

    def test_unknown_brain_is_refused(self) -> None:
        self.assertIn("Unknown assistant", self.manager.send_user_message("/brain gpt"))
        self.assertEqual(self.manager.brain_name, "frontier")



class TestSummaries(ConversationTestCase):

    def test_new_conversation_summarizes_the_old_one_and_search_finds_it(self):
        self.engine.set_next_response(reply('CALL add_event {"title": "Dentist prep", "start": "5:00 PM", "duration": "30 min"}'))
        self.engine.set_next_response(reply("Added Dentist prep at 5."))
        self.manager.send_user_message("can you add dentist prep at 5")
        old = self.manager.conversation.id
        self.manager.new_conversation()
        from thirties_core.memory import ConversationStore
        summary = ConversationStore(self.manager.scheduler.state_db).get(old).summary
        self.assertIn('started with "can you add dentist prep at 5"', summary)
        self.assertIn("Added Dentist prep", summary)
        out = self.manager.execute_tool("search_history", {"query": "dentist"})
        self.assertTrue(out.splitlines()[1].startswith("- 2026-10-15 (summary"), out)


if __name__ == "__main__":
    unittest.main()


class TestFreshLists(unittest.TestCase):

    def test_lists_are_read_again_when_joplin_changed(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock
        set_debug_time(at("09:00"))
        self.addCleanup(set_debug_time, None)
        db = Path(temp_dir("thirties_tmp_")) / "database.sqlite"
        db.write_text("")
        joplin = MagicMock()
        joplin.config.resolve_joplin_db_path.return_value = db
        dana = TaskItem(id="z", source_notebook="1. Tasks", title="Read Dana's text")
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [dana], []
        sched = make_scheduler()
        plan, pending = sched.build_day_plan(DAY)
        manager = ConversationManager(plan, [], pending, sched, joplin_engine=joplin,
                                      inference_engine=MockInferenceEngine(), active_notes=[])
        manager.refresh()
        self.assertEqual([t.title for t in manager.tools.services.tasks], ["Read Dana's text"])
        joplin.fetch_tasks.return_value = []  # ticked in Joplin
        manager.refresh()
        self.assertEqual(len(manager.tools.services.tasks), 1)  # unchanged file: not read again
        os.utime(db, (1, 2))
        manager.refresh()
        self.assertEqual(manager.tools.services.tasks, [])
        self.assertEqual(manager.brain.tasks, [])


class TestTimesSaidEarlier(ConversationTestCase):

    def test_a_time_the_user_gave_this_morning_stays_true_all_day(self) -> None:
        self.engine.responses = [reply("Got it."), reply("Packing now keeps the 12:15 Uber on track.")]
        self.manager.send_user_message("I MUST be in an Uber to the airport by 12:15")
        out = self.manager.send_user_message("packing now")
        self.assertEqual(out, "Packing now keeps the 12:15 Uber on track.")  # not "12:00" (traveller, 11:18)
