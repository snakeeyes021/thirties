"""SLM brain: Python-side behavior with a scripted stand-in for Gemma."""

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
    TaskItem(id="t1", source_notebook="1. Tasks", title="Hardware store help desk", parent_note_title="Errands/Admin",
             parent_note_id="n1", section="Active", is_checkbox_item=True),
    TaskItem(id="t2", source_notebook="1. Tasks", title="Message Riley about the book club",
             parent_note_title="Errands/Admin", parent_note_id="n1", section="Probation", someday=True),
    TaskItem(id="t3", source_notebook="3. Creative", title="Text search for The Acme brochure",
             parent_note_title="Acme Piece", parent_note_id="n2", deferred_count=3),
    TaskItem(id="t4", source_notebook="2. Dev", title="Fix the media server", parent_note_title="bookshelf", parent_note_id="n3"),
    TaskItem(id="t5", source_notebook="1. Tasks", title="Write birthday cards", parent_note_title="Birthday To-Do",
             parent_note_id="n4"),
    TaskItem(id="t6", source_notebook="4. Media", title="Read The Copper Atlas", parent_note_title="Recommendations",
             parent_note_id="n5"),
]


class FakeSession:
    def __init__(self, replies, default='{"actions":[{"type":"chat"}]}'):
        self.replies = replies
        self.seen = []
        self.default = default

    def ask(self, text):
        self.seen.append(text)
        if self.replies:
            return self.replies.pop(0)
        if "DRAFT:\n" in text:
            return text.split("DRAFT:\n", 1)[1]  # voice: echo the draft unchanged
        return self.default

    def close(self):
        pass


class FakeRuntime:
    def __init__(self):
        self.parse_replies, self.pick_replies, self.voice_replies = [], [], []
        self.parse = FakeSession(self.parse_replies)
        self.pick = FakeSession(self.pick_replies)
        self.voice = FakeSession(self.voice_replies)

    def parser(self, system):
        if system.startswith("You are Thirties, a warm"):
            return self.voice
        return self.pick if system.startswith("You help choose") else self.parse

    json_replies = []

    def json_call(self, system, user, schema, max_output_tokens=256):
        return self.json_replies.pop(0) if self.json_replies else {"actions": []}

    def text_call(self, system, user, max_output_tokens=120):
        return "Happy to help!"


def actions(*items):
    return json.dumps({"actions": list(items)})


class SlmTestCase(unittest.TestCase):

    def setUp(self):
        set_debug_time(at("16:40"))
        self.addCleanup(set_debug_time, None)
        self.rt = FakeRuntime()
        self.sched = make_scheduler([event("dentist", "18:00", "18:30", "Dentist")])
        plan, pending = self.sched.build_day_plan(DAY)
        tasks = [copy.copy(t) for t in TASKS]  # tools change items (urgency, horizon): never the shared ones
        self.m = ConversationManager(plan, tasks, pending, self.sched, active_notes=[],
                                     brain=None, inference_engine=None)
        self.brain = SlmBrain(self.m.tools, tasks=list(tasks), runtime=self.rt)
        self.m.brain = self.brain
        self.m._load(None)

    def say(self, text, *parse):
        """The brain's own reply (the AM/PM pass that follows is tested in test_clock and below)."""
        self.rt.parse_replies.append(actions(*parse) if parse and isinstance(parse[0], dict) else (parse[0] if parse else ""))
        self.shown = self.m.send_user_message(text)
        return self.m.last_raw_reply


class TestSchedulingActions(SlmTestCase):

    def test_work_ran_long_and_pronoun_followup(self):
        out = self.say("work went til 4:30", {"type": "move", "target": "work", "end": "4:30"})
        self.assertIn("Work now ends at 4:30 PM.", out)
        self.say("walk at 5 for half an hour", {"type": "add", "title": "Walk", "start": "5", "duration": "half an hour"})
        self.assertEqual(occupant(self.m.day_plan, "17:00"), "Walk")
        out = self.say("push it back half an hour", {"type": "move", "target": "it", "shift": "+30 minutes"})
        self.assertIn("Moved Walk to 5:30 PM – 6:00 PM", out)
        out = self.say("and another half hour", {"type": "move", "target": "it", "shift": "+30 minutes"})
        self.assertIn("Dentist", out)  # can't run into the fixed appointment

    def test_time_without_am_pm_is_read_sensibly(self):
        self.say("composing at 7 for 2 chunks", {"type": "add", "title": "Composing", "start": "7", "duration": "2 chunks"})
        self.assertEqual(occupant(self.m.day_plan, "19:30"), "Composing")  # 7 PM: 7 AM has passed

    def test_move_reads_time_near_the_item(self):
        self.say("dinner at 7", {"type": "add", "title": "Dinner", "start": "7:00 PM", "duration": "1 hour"})
        self.say("dinner from 8 to 9 instead", {"type": "move", "target": "dinner", "start": "8", "end": "9"})
        self.assertEqual(occupant(self.m.day_plan, "20:00"), "Dinner")

    def test_relative_placement_and_slide(self):
        self.say("dinner at 7 then reading at 8", {"type": "add", "title": "Dinner", "start": "7:00 PM", "duration": "1 hour"},
                 {"type": "add", "title": "Reading", "start": "8:00 PM", "duration": "1 hour"})
        out = self.say("email the plumber right after dinner, an hour, slide things back",
                       {"type": "add", "title": "Email the plumber", "after": "dinner", "duration": "an hour", "push": True})
        self.assertIn("Added Email the plumber: 8:00 PM – 9:00 PM", out)  # golden: the on-device brain's reply
        self.assertIn("Reading now 9:00 PM – 10:00 PM", out)

    def test_actions_that_depend_on_later_ones_are_retried(self):
        self.say("brochure review 9 to 10", {"type": "add", "title": "Brochure review", "start": "9", "end": "10"})
        out = self.say("email plumber 9 to 10 and push the brochure review to 10 to 11",
                       {"type": "add", "title": "Email plumber", "start": "9", "end": "10"},
                       {"type": "move", "target": "brochure review", "start": "10", "end": "11"})
        self.assertIn("Added Email plumber: 9:00 PM – 10:00 PM", out)
        self.assertIn("Brochure review to 10:00 PM – 11:00 PM", out)  # moved, as asked
        self.assertNotIn("overlap", out)
        self.assertNotIn("couldn't", out)

    def test_tool_errors_are_humane(self):
        self.say("reading 8 to 9", {"type": "add", "title": "Reading", "start": "8", "end": "9"})
        self.say("tv 9 to 10", {"type": "add", "title": "TV", "start": "9", "end": "10"})
        out = self.say("move reading to 9", {"type": "move", "target": "reading", "start": "9", "end": "10"})
        self.assertNotIn("replace_overlaps", out)
        self.assertNotIn("[id", out)

    def test_option_number_with_more_requests(self):
        self.say("gym 5:30 to 6:30", {"type": "add", "title": "Gym", "start": "5:30", "end": "6:30"})
        out = self.say("2. Also add 30 minutes of travel time at 7:30",
                       {"type": "add", "title": "Travel", "start": "7:30", "duration": "30 minutes"})
        self.assertIn("Added Gym: 6:30 PM", out)
        self.assertIn("Added Travel", out)

    def test_conflict_offers_options_and_choice_applies(self):
        out = self.say("gym 5:30 to 6:30", {"type": "add", "title": "Gym", "start": "5:30", "end": "6:30"})
        self.assertIn("would overlap Dentist", out)
        self.assertIn("1. do it 5:30 PM – 6:00 PM", out)
        out = self.say("the first one", {"type": "choose", "option": 1})
        self.assertIn("Added Gym: 5:30 PM – 6:00 PM", out)
        self.assertEqual(self.brain.state.proposal, [])

    def test_swap_with_ordinal_reference(self):
        for title, start in [("Upgrades", "7:00 PM"), ("Shower", "8:00 PM"), ("Upgrades", "8:30 PM")]:
            self.say(f"{title} at {start}", {"type": "add", "title": title, "start": start, "duration": "30 minutes"})
        out = self.say("switch the shower and the second upgrades", {"type": "swap", "target": "shower", "other": "second upgrades"})
        self.assertIn("Swapped", out)
        self.assertEqual(occupant(self.m.day_plan, "20:00"), "Upgrades")
        self.assertEqual(occupant(self.m.day_plan, "20:30"), "Shower")

    def test_ordinal_in_message_settles_ambiguity_and_thirties_work(self):
        self.say("upgrades at 7 and again at 9", {"type": "add", "title": "Upgrades", "start": "7", "duration": "30 minutes"},
                 {"type": "add", "title": "Upgrades", "start": "9", "duration": "30 minutes"})
        out = self.say("make that first upgrades block 3 thirties",
                       {"type": "move", "target": "upgrades", "duration": "3 thirties"})
        self.assertIn("Moved Upgrades to 7:00 PM – 8:30 PM", out)

    def test_clock_time_settles_ambiguity(self):
        self.say("upgrades at 7 and again at 9", {"type": "add", "title": "Upgrades", "start": "7", "duration": "30 minutes"},
                 {"type": "add", "title": "Upgrades", "start": "9", "duration": "30 minutes"})
        out = self.say("the 9 PM one should end at 10", {"type": "move", "target": "upgrades", "end": "10"})
        self.assertIn("Moved Upgrades to 9:00 PM – 10:00 PM", out)

    def test_move_to_tomorrow(self):
        self.say("email at 5", {"type": "add", "title": "Email", "start": "5", "duration": "30 minutes"})
        out = self.say("push the email to tomorrow at 9", {"type": "move", "target": "email", "to_day": "tomorrow", "start": "9"})
        self.assertIn("Friday, October 16, 9:00 AM – 9:30 AM", out)

    def test_misfiled_end_times_are_repaired(self):
        out = self.say("reading at 8 until 9:30", {"type": "add", "title": "Reading", "start": "8", "duration": "until 9:30"})
        self.assertIn("8:00 PM – 9:30 PM", out)
        out = self.say("piano 10 to 11 tonight", {"type": "add", "title": "Piano", "start": "10 to 11"})
        self.assertIn("10:00 PM – 11:00 PM", out)

    def test_time_of_day_words(self):
        out = self.say("piano late afternoon for an hour", {"type": "add", "title": "Piano", "start": "late afternoon", "duration": "an hour"})
        self.assertIn("4:30 PM – 5:30 PM", out)
        self.say("x", {"type": "move", "target": "work", "end": "4:00"})
        out = self.say("walk after work", {"type": "add", "title": "Walk", "start": "after work", "duration": "30 min"})
        self.assertIn("Walk", out)

    def test_unreadable_time_asks_and_move_of_missing_item_becomes_add(self):
        out = self.say("piano sometime", {"type": "add", "title": "Piano", "start": "whenever", "duration": "2 hours"})
        self.assertEqual(out, "What time should I put Piano?")
        out = self.say("piano 7 to 9, and lunch with Kim at 9:30", {"type": "move", "target": "piano", "start": "7", "end": "9"},
                       {"type": "add", "title": "Lunch with Kim", "start": "9:30", "duration": "1 hour"})
        self.assertIn("Added Piano: 7:00 PM – 9:00 PM", out)
        self.assertIn("Added Lunch with Kim", out)

    def test_unknown_duration_is_guessed_so_chains_still_work(self):
        out = self.say("dinner at 6:30 then laundry then reading after laundry",
                       {"type": "add", "title": "Dinner", "start": "6:30", "duration": "1 hour"},
                       {"type": "add", "title": "Laundry", "after": "dinner", "duration": "unknown"},
                       {"type": "add", "title": "Reading", "after": "laundry", "duration": "1 hour"})
        line_with(out, "Laundry", "7:30 PM", "8:30 PM", "guessed")  # an unknown length: a guess, and said so
        self.assertEqual(occupant(self.m.day_plan, "19:30"), "Laundry")
        self.assertIn("Added Reading: 8:30 PM – 9:30 PM", out)

    def test_slide_everything_after_and_never_touch_sleep_unasked(self):
        for title, start, end in [("Upgrades", "7:00", "8:00"), ("Chores", "8:00", "9:00")]:
            self.say(f"{title} {start} to {end}", {"type": "add", "title": title, "start": start, "end": end})
        out = self.say("lunch at 7 for 30 minutes and slide everything after it later",
                       {"type": "add", "title": "Lunch", "start": "7", "duration": "30 minutes"},
                       {"type": "move", "target": "chores", "shift": "+30 minutes"},
                       {"type": "move", "target": "sleep", "shift": "+30 minutes"})
        self.assertIn("Added Lunch: 7:00 PM – 7:30 PM", out)
        self.assertEqual(occupant(self.m.day_plan, "19:30"), "Upgrades")
        self.assertEqual(occupant(self.m.day_plan, "20:30"), "Chores")
        self.assertEqual(occupant(self.m.day_plan, "23:00"), "Sleep")

    def test_clean_list_for_part_of_the_day(self):
        self.say("reading at 7", {"type": "add", "title": "Reading", "start": "7", "duration": "1 hour"})
        out = self.say("show me a clean list of the evening", {"type": "question", "topic": "schedule"})
        self.assertTrue(out.startswith("Here's the evening:"), out)
        self.assertTrue(out.endswith("- 7:00 PM – Reading"), out)
        self.assertNotIn("Sleep", out)
        self.assertNotIn("daylight", out)

    def test_whole_day_wins_over_part_words(self):
        self.say("reading at 7", {"type": "add", "title": "Reading", "start": "7", "duration": "1 hour"})
        out = self.say("show me the whole day starting from the morning", {"type": "question", "topic": "schedule"})
        self.assertTrue(out.startswith("Here's today:"), out)
        self.assertIn("Work", out)
        self.assertIn("Reading", out)

    def test_bare_number_is_a_clock_time_and_a_length_alone_changes_the_last_item(self):
        self.say("piano 7 to 8", {"type": "add", "title": "Piano", "start": "7", "end": "8"})
        out = self.say("move piano to 9", {"type": "move", "target": "piano", "duration": "9"})
        self.assertIn("9:00 PM – 10:00 PM", out)
        out = self.say("for an hour and a half", {"type": "add", "title": "For 90 minutes"})
        self.assertNotIn("Added", out)
        piano = next(s for s in self.m.day_plan.spans if s.title == "Piano")
        self.assertEqual(piano.duration_minutes, 90)

    def test_items_on_other_days_can_be_referred_to(self):
        self.say("email the plumber tomorrow at 8", {"type": "add", "title": "Email the plumber", "start": "8:00 AM",
                                                         "duration": "30 minutes", "day": "tomorrow"})
        out = self.say("walk tmrw at 7:30 for an hour", {"type": "add", "title": "Walk", "start": "7:30 AM",
                                                          "duration": "1 hour", "day": "tomorrow"})
        self.assertIn("Added Walk", out)  # it shares the time: nothing else moves unasked (item 17)
        self.assertNotIn("To make room", out)
        out = self.say("actually move the plumber email to 9:30", {"type": "move", "target": "plumber email",
                                                                      "start": "9:30 AM"})
        self.assertIn("Moved", out)
        tomorrow = self.sched.build_day_plan(DAY + timedelta(days=1))[0]
        email = next(s for s in tomorrow.spans if s.title == "Email the plumber")
        self.assertEqual(email.start_dt.strftime("%H:%M"), "09:30")

    def test_guards_against_common_misparses(self):
        self.say("composing 7 to 8", {"type": "add", "title": "Composing", "start": "7", "end": "8"})
        self.say("reading 9 to 10", {"type": "add", "title": "Reading", "start": "9", "end": "10"})
        # "back" is later, whatever sign the model wrote
        out = self.say("slide composing back 30 mins", {"type": "move", "target": "composing", "shift": "-30 minutes"})
        self.assertIn("7:30 PM", out)
        # naming an item that's already planned moves it rather than adding a second one
        out = self.say("put composing right after the dentist", {"type": "add", "title": "Composing", "after": "dentist"})
        self.assertEqual([s.title for s in self.m.day_plan.spans].count("Composing"), 1)
        self.assertEqual(occupant(self.m.day_plan, "18:30"), "Composing")
        # "before X" in the start field is a placement, not a time
        out = self.say("stretch for 30 min before reading", {"type": "add", "title": "Stretch", "start": "before Reading",
                                                             "duration": "30 minutes"})
        self.assertEqual(occupant(self.m.day_plan, "20:30"), "Stretch")
        # a day off removes work, and only work
        out = self.say("I took the day off", {"type": "remove", "target": "work"}, {"type": "remove", "target": "reading"})
        titles = [s.title for s in self.m.day_plan.active_spans()]
        self.assertNotIn("Work", titles)
        self.assertIn("Reading", titles)

    def test_typos_and_self_corrections(self):
        out = self.say("meditatoin at 7pm for 20 mins", {"type": "add", "title": "Meditation", "start": "7pm", "duration": "20 mins"})
        self.assertIn("Added Meditation", out)
        out = self.say("I need to make meditation happen at some point", {"type": "add", "title": "Meditation"})
        self.assertNotIn("Moved", out)

    def test_no_is_never_yes(self):
        self.rt.pick_replies.append('{"picks": [1, 2]}')
        self.say("ideas for tonight?", {"type": "suggest", "topic": "tonight"})
        out = self.say("nah don't do that, I'm wiped", {"type": "confirm"})
        self.assertNotIn("Done", out)
        self.assertEqual(self.brain.state.proposal, [])

    def test_what_the_user_sees_keeps_am_pm(self):
        self.say("dinner at 7 for an hour", {"type": "add", "title": "Dinner", "start": "7", "duration": "1 hour"})
        self.assertTrue(self.shown.startswith("Added Dinner: 7:00 PM – 8:00 PM (1h)."), self.shown)  # it's 4:40 PM

    def test_no_length_given_uses_how_long_it_usually_takes(self):
        from thirties_core.models import EventSpan, SpanCategory, SpanStatus
        for d in range(1, 4):
            start = at("10:00", -d)
            span = EventSpan(f"r{d}", "Reading", start, start + timedelta(hours=1), SpanCategory.ACTIVITY)
            span.status, span.time_source = SpanStatus.DONE, "reported"
            span.actual_start, span.actual_end = start, start + timedelta(minutes=45)
            self.sched.state_db.upsert_span(span)
        out = self.say("reading at 8", {"type": "add", "title": "Reading", "start": "8"})
        line_with(out, "Reading", "8:00 PM", "8:45 PM", "45m", "usually")
        reading = next(s for s in self.m.day_plan.spans if s.title == "Reading")
        self.assertEqual(reading.duration_minutes, 45)  # the real length stays underneath

    def test_short_items_are_told_by_their_thirty(self):
        self.say("message riley at 7, 10 minutes", {"type": "add", "title": "Message Riley", "start": "7", "duration": "10 minutes"})
        out = self.say("and feed the fish at 7 too, 5 min", {"type": "add", "title": "Feed the fish", "start": "7", "duration": "5 min"})
        self.assertEqual(out.splitlines()[0], "Added Feed the fish at 7:00 PM, after Message Riley.")

    def test_start_now(self):
        out = self.say("start upgrades now for an hour", {"type": "add", "title": "Upgrades", "start": "now", "duration": "an hour"})
        self.assertIn("4:40 PM – 5:40 PM", out)  # the user's now is this minute: never rounded into the past

    def test_invented_add_is_dropped_and_missing_move_becomes_add(self):
        out = self.say("dinner at 7", {"type": "add", "title": "Dinner", "start": "7", "duration": "1 hour"},
                       {"type": "add", "title": "Inspiration for Acme", "start": "8", "duration": "1 hour"})
        self.assertNotIn("Acme", out)
        out = self.say("put laundry at 9", {"type": "move", "target": "laundry", "start": "9"})
        self.assertIn("Added Laundry", out)

    def test_add_without_time_asks(self):
        out = self.say("I need to make dinner at some point", {"type": "add", "title": "Dinner"})
        self.assertEqual(out, "When should I put Dinner?")


class TestProposalsAndOutcomes(SlmTestCase):

    def test_suggestion_skips_someday_uses_picker_and_confirm_adds(self):
        self.rt.pick_replies.append('{"picks": [2, 1]}')
        out = self.say("what should I do tonight?", {"type": "suggest", "topic": "tonight"})
        self.assertNotIn("Riley", out)
        self.assertTrue(out.startswith("How about:"), out)
        self.assertIn("Candidates:", self.rt.pick.seen[-1])
        first_two = [l for l in out.splitlines() if l[:2] in ("1.", "2.")]
        self.assertEqual(len(first_two), 2)
        out = self.say("yes please", {"type": "confirm"})
        self.assertTrue(out.startswith("Done:\n"), out)
        self.assertEqual(len([l for l in out.splitlines() if l.startswith("- ")]), 2, out)
        self.assertNotIn("(1h)", out)

    def test_replies_to_a_proposal_are_read_deterministically(self):
        self.rt.pick_replies.append('{"picks": [1, 2]}')
        self.say("ideas for tonight?", {"type": "suggest", "topic": "tonight"})
        proposed = self.brain.state.proposal[1]["title"]
        out = self.say("the second one", {"type": "add", "title": proposed, "start": "8"})  # model re-adds it
        self.assertEqual(out.count("Added "), 1)
        self.assertIn(proposed, out)
        self.rt.pick_replies.append('{"picks": [1, 2]}')
        self.say("more ideas?", {"type": "suggest", "topic": "tonight"})
        out = self.say("nah", "")
        self.assertIn("leave those off", out)
        self.assertEqual(self.brain.state.proposal, [])

    def test_proposal_survives_a_restart(self):
        self.rt.pick_replies.append('{"picks": [1]}')
        self.say("ideas?", {"type": "suggest", "topic": "tonight"})
        again = ConversationManager(self.sched.build_day_plan(DAY)[0], list(TASKS), [], self.sched, active_notes=[])
        brain = SlmBrain(again.tools, tasks=list(TASKS), runtime=self.rt)
        again.brain = brain
        again._load(again.conversation)
        self.rt.parse_replies.append(actions({"type": "confirm"}))
        self.assertIn("Added", again.send_user_message("yes"))

    def test_outcomes_and_energy(self):
        self.say("taxes at 2", {"type": "add", "title": "Taxes", "start": "2:00 PM", "duration": "1 hour"})
        out = self.say("finished the taxes around 3:30", {"type": "outcome", "target": "taxes", "status": "done", "finished": "3:30"})
        self.assertIn("Nice work: Taxes is done.", out)
        span = next(s for s in self.sched.build_day_plan(DAY)[0].spans if s.title == "Taxes")
        self.assertEqual((span.status.value, span.actual_end, span.time_source), ("done", at("15:30"), "estimated"))
        out = self.say("I'm wiped", {"type": "energy", "level": 1})
        self.assertIn("low on energy", out)
        self.assertIn("already light", out)  # nothing heavy is left today: nothing to propose

    def test_memory_and_profile(self):
        self.say("fyi probation is stuff I won't do", {"type": "remember", "text": "Probation items are maybes"})
        self.say("I want to finish The Acme brochure by December", {"type": "profile", "text": "Wants to finish The Acme brochure by December"})
        services = self.m.tools.services
        self.assertEqual(services.memory.notes()[0].text, "Probation items are maybes")
        self.assertIn("Acme", services.profile.sections()["Near-term goals"])

    def test_questions_and_chat(self):
        out = self.say("when am I free tonight?", {"type": "question", "topic": "free time tonight"})
        self.assertTrue(out.startswith("You're free"), out)
        self.assertEqual(self.say("thanks!", {"type": "chat"}), "You're welcome!")
        self.assertEqual(self.say("how's it going", {"type": "chat"}), "Happy to help!")

    def test_show_my_day_never_becomes_small_talk(self):
        self.say("dinner at 7", {"type": "add", "title": "Dinner", "start": "7", "duration": "1 hour"})
        out = self.say("can you show me the whole day as a clean list now?", {"type": "chat"})
        self.assertTrue(out.startswith("Here's today:"), out)
        self.assertTrue(out.endswith("\n7:00 PM – 8:00 PM Dinner"), out)  # the whole day: a line per item

    def test_answers_in_chunks_when_the_user_counts_in_chunks(self):
        out = self.say("when am I free tonight?", {"type": "question", "topic": "free time tonight"})
        self.assertNotIn("chunk", out)
        out = self.say("where can I fit something that takes three chunks tonight?",
                       {"type": "question", "topic": "free time tonight"})
        self.assertRegex(out, r"\(\d+ chunks\)")
        out = self.say("meeting at 8, three chunks", {"type": "add", "title": "Meeting", "start": "8", "duration": "3 chunks"})
        line_with(out, "Meeting", "8:00 PM", "9:30 PM", "3 chunks")
        self.assertEqual(occupant(self.m.day_plan, "21:00"), "Meeting")

    def test_fill_the_evening_until_a_time(self):
        self.rt.pick_replies.append('{"picks": [2, 1]}')
        out = self.say("could you fill up my evening with stuff from my backlog, until 9?",
                       {"type": "question", "topic": "backlog"})
        self.assertTrue(out.startswith("How about:"), out)
        starts = [l.split(" – ")[0].split(". ", 1)[1] for l in out.splitlines() if l[:1].isdigit()]
        self.assertEqual(starts, ["5:00 PM", "6:30 PM", "7:30 PM", "8:30 PM"], out)  # around the dentist, until 9
        self.assertIn("4. 8:30 PM – Write birthday cards\n", out)
        out = self.say("sure", {"type": "confirm"})
        self.assertTrue(out.startswith("Done:"), out)

    def test_readding_proposed_items_takes_them_as_proposed(self):
        self.rt.pick_replies.append('{"picks": [1, 2]}')
        out = self.say("fill up my free time this evening until 9 from the backlog", {"type": "suggest", "topic": "evening"})
        self.assertNotIn("You're free", out)
        proposal = list(self.brain.state.proposal)
        out = self.say("those sound good, let's do all of them. show me the evening",
                       *[{"type": "add", "title": p["title"], "start": p["start"], "duration": "30 minutes"} for p in proposal],
                       {"type": "question", "topic": "schedule"})
        self.assertTrue(out.startswith("Done:"), out)
        self.assertNotIn("Added", out)
        first = next(s for s in self.m.day_plan.spans if s.title == proposal[0]["title"])
        self.assertEqual(first.duration_minutes, 60)

    def test_fill_an_explicit_window_without_a_placeholder_item(self):
        self.rt.pick_replies.append('{"picks": [1, 2]}')
        out = self.say("can you fill the four chunks from 7:00 PM to 9:00 PM with tasks from my backlog?",
                       {"type": "add", "title": "Backlog tasks", "start": "7:00 PM", "end": "9:00 PM"})
        self.assertTrue(out.startswith("How about:"), out)
        self.assertNotIn("Backlog tasks", out)
        starts = [l.split(" – ")[0].split(". ", 1)[1] for l in out.splitlines() if l[:1].isdigit()]
        self.assertEqual(starts, ["7:00 PM", "8:00 PM"], out)

    def test_swap_one_item_of_a_pending_plan(self):
        self.rt.pick_replies.append('{"picks": [2, 1]}')
        self.say("could you fill up my evening with stuff from my backlog, until 9?", {"type": "suggest", "topic": "evening"})
        before = [p["title"] for p in self.brain.state.proposal]
        out = self.say("looks good, but not feeling the hardware store thing today, swap it for something else",
                       {"type": "suggest", "topic": "evening"})
        after = [p["title"] for p in self.brain.state.proposal]
        self.assertTrue(out.startswith("Here's the plan with Hardware store help desk swapped out:"), out)
        self.assertEqual(len(after), len(before))
        self.assertNotIn("Hardware store help desk", after)
        self.assertEqual([p for p in after if p in before], [p for p in before if p != "Hardware store help desk"])
        out = self.say("perfect, thanks", {"type": "confirm"})
        self.assertTrue(out.startswith("Done:"), out)

    def test_you_pick_makes_the_plan(self):
        self.rt.pick_replies.append('{"picks": [1]}')
        out = self.say("idk, just pick whatever and put together a schedule for my evening",
                       {"type": "question", "topic": "what kind of activities"})
        self.assertTrue(out.startswith("Done:"), out)
        self.assertNotEqual(occupant(self.m.day_plan, "17:00"), None)

    def test_pick_for_me_accepts_a_pending_proposal(self):
        self.rt.pick_replies.append('{"picks": [1, 2]}')
        self.say("ideas for tonight?", {"type": "suggest", "topic": "tonight"})
        out = self.say("any of those work honestly, just pick a few and slot them in", {"type": "chat"})
        self.assertTrue(out.startswith("Done:"), out)

    def test_where_could_it_go_is_about_open_time(self):
        out = self.say("I have a client call tonight, at least 3 chunks. where could it go?",
                       {"type": "suggest", "topic": "tonight"})
        self.assertTrue(out.startswith("You're free"), out)
        self.assertIn("chunks", out)
        self.assertNotIn("5:00 PM", out)  # only an hour before the dentist: too short

    def test_answering_when_completes_the_pending_add(self):
        out = self.say("I want a walk soon", {"type": "add", "title": "Walk", "duration": "30 minutes"})
        self.assertEqual(out, "When should I put Walk?")
        out = self.say("5 pm. how much free time do I have before bed?", {"type": "chat"})
        self.assertIn("Added Walk: 5:00 PM – 5:30 PM", out)
        self.assertIn("You're free", out)

    def test_unparseable_output_falls_back(self):
        out = self.say("hmm", "sorry I can't do JSON")
        self.assertEqual(out, "Happy to help!")


class TestVoice(SlmTestCase):

    def setUp(self):
        super().setUp()
        self.say("taxes 8 to 9", {"type": "add", "title": "Taxes", "start": "8", "end": "9"})

    def test_natural_rewrite_is_used_when_facts_survive(self):
        self.rt.voice_replies.append("Woohoo, Taxes is done! Nice work.")
        out = self.say("did the taxes", {"type": "outcome", "target": "taxes", "status": "done"})
        self.assertEqual(out, "Woohoo, Taxes is done! Nice work.")

    def test_rewrite_that_drops_a_title_is_rejected(self):
        self.rt.voice_replies.append("Nice work, all done!")
        out = self.say("did the taxes", {"type": "outcome", "target": "taxes", "status": "done"})
        self.assertEqual(out, "Nice work: Taxes is done.")

    def test_rewrite_that_changes_a_time_is_rejected(self):
        self.rt.voice_replies.append("You're open from 4:30 PM to 7:00 PM!")
        out = self.say("when am I free tonight?", {"type": "question", "topic": "free time tonight"})
        self.assertNotIn("7:00 PM!", out)

    def test_long_replies_skip_the_rewrite(self):
        out = self.say("walk at 5", {"type": "add", "title": "Walk", "start": "5", "duration": "30 minutes"})
        self.assertTrue(out.startswith("Added Walk"), out)
        self.assertEqual(self.rt.voice.seen, [])


class TestParsingHelpers(unittest.TestCase):

    def test_extract_json(self):
        self.assertEqual(extract_json('```json\n{"actions": []}\n```'), {"actions": []})
        self.assertEqual(extract_json('Sure! {"a": {"b": 1}} trailing'), {"a": {"b": 1}})
        self.assertIsNone(extract_json("no json here"))



class TestJoplinLists(SlmTestCase):

    def setUp(self):
        super().setUp()
        from unittest.mock import MagicMock
        self.api = FakeJoplinAPI({"n1": {"id": "n1", "body": "- [ ] Hardware store help desk\n"},
                                  "n2": {"id": "n2", "body": "- [ ] Text search for The Acme brochure\n"}})
        joplin = MagicMock()
        joplin.api_client = self.api
        self.m.tools.services.joplin = joplin
        self.sched.config.joplin.write_back, self.sched.config.joplin.api_token = True, "tok"
        self.rt.json_replies = []
        acme = TaskItem(id="t3c", source_notebook="3. Creative", title="Text search for The Acme brochure",
                           parent_note_title="Acme Piece", parent_note_id="n2", is_checkbox_item=True, deferred_count=3)
        self.brain.tasks = [t for t in self.brain.tasks if t.id != "t3"] + [acme]
        self.m.tools.services.tasks = [t for t in self.m.tools.services.tasks if t.id != "t3"] + [acme]

    def test_add_to_a_list(self):
        out = self.say("add buy stamps to my errands/admin list", {"type": "add", "title": "Buy stamps"})
        self.assertEqual(out, "Added 'Buy stamps' to Errands/Admin.")
        self.assertIn("- [ ] Buy stamps", self.api.notes["n1"]["body"])

    def test_put_it_on_a_list_means_the_item_just_planned(self):
        self.say("message riley back at 5", {"type": "add", "title": "Message Riley back", "start": "5", "duration": "15 min"})
        out = self.say("also put it on my errands/admin list", {"type": "add", "title": "It"})
        self.assertEqual(out, "Added 'Message Riley back' to Errands/Admin.")
        self.api.notes["n1"]["body"] = "- [ ] Hardware store help desk\n"
        out = self.say("can you also make sure that's on my errands/admin list?", {"type": "add", "title": "Message Riley back"})
        self.assertEqual(out, "Added 'Message Riley back' to Errands/Admin.")

    def test_break_down_then_schedule_the_first_step(self):
        self.say("acme text search at 5", {"type": "add", "title": "Text search for The Acme brochure", "start": "5"})
        self.rt.json_replies.append({"steps": ["List three poets", "Read one poem aloud", "Note lines that fit"]})
        out = self.say("ugh, that's too big, I can't get started", {"type": "chat"})
        self.assertIn("1. List three poets", out)
        self.assertIn("add these to Joplin", out)
        out = self.say("yes please", {"type": "confirm"})
        line_with(out, "3 steps", "Text search for The Acme brochure")
        self.assertIn("    - [ ] List three poets", self.api.notes["n2"]["body"])
        self.assertIn('Want to start with "List three poets"', out)
        out = self.say("sure", {"type": "confirm"})
        self.assertIn("List three poets", out)



class TestMessages(SlmTestCase):

    def test_remind_me_parses_day_time_and_text_in_python(self):
        out = self.say("remind me next week to water my pet alligator", {"type": "add", "title": "Water alligator"})
        self.assertEqual(out, "Okay: Water my pet alligator, Monday, October 19 at 9:00 AM, on the plan, "
                              "and I'll ping you then.")
        out = self.say("hey remind me saturday at 3 to call grandma", {"type": "chat"})
        self.assertEqual(out, "Okay: Call grandma, Saturday, October 17 at 3:00 PM, on the plan, and I'll ping you "
                              "then.")
        out = self.say("ping me in 20 minutes about the laundry", {"type": "chat"})
        self.assertEqual(out, "Okay, I'll ping you Thursday, October 15 at 5:00 PM: The laundry")  # just a message

    def test_remind_me_what_is_a_question_and_today_gets_a_sensible_time(self):
        out = self.say("remind me what we agreed on for composing", {"type": "question", "topic": "past composing"})
        self.assertNotIn("ping you", out)
        out = self.say("remind me to pay the electric bill sometime today", {"type": "add", "title": "Electric bill"})
        self.assertEqual(out, "Okay: Pay the electric bill, Thursday, October 15 at 6:30 PM, on the plan, and I'll "
                              "ping you then.")

    def test_stop_asking_mutes_the_item_just_asked_about(self):
        self.say("taxes 2 to 3", {"type": "add", "title": "Taxes", "start": "2:00 PM", "end": "3:00 PM"})
        self.m.add_assistant_message("👋 Just checking in: did you get to Taxes?")
        out = self.say("not yet, but no need to keep asking, I'll let you know", {"type": "chat"})
        self.assertTrue(out.startswith("I won't ask about Taxes again;"), out)
        out = self.say("and stop checking in for today please", {"type": "chat"})
        self.assertIn("Check-ins paused until", out)


    def test_yes_to_the_morning_rollover(self):
        y = DAY - timedelta(days=1)
        from tests.fixtures import TZ
        from datetime import datetime, time as _t
        from thirties_core.models import EventSpan, SpanCategory
        self.sched.state_db.upsert_span(EventSpan("tx", "Taxes", datetime.combine(y, _t(19), TZ),
                                                  datetime.combine(y, _t(20), TZ), SpanCategory.TASK))
        self.m.add_assistant_message(self.m.execute_tool("rollover_proposal", {}))
        out = self.say("yes please", {"type": "chat"})
        self.assertNotIn("Rolled into today", out)  # carry.py (11-05): nothing rolls into today by itself
        self.assertNotIn("Taxes", [s.title for s in self.m.day_plan.spans])


class TestFromTheMilestoneRun(SlmTestCase):
    """Failures the 0.1 milestone day sim found."""

    def test_starting_something_isnt_finishing_it(self):
        self.say("laundry at 5", {"type": "add", "title": "Laundry", "start": "5:00 PM", "duration": "1 hour"})
        out = self.say("starting laundry now", {"type": "outcome", "target": "laundry", "status": "done"})
        self.assertEqual(out, "Got it, Laundry is underway. The plan is unchanged.")  # the start is noted, nothing moves
        laundry = next(s for s in self.m.day_plan.spans if s.title == "Laundry")
        self.assertEqual(laundry.status.value, "planned")
        self.assertEqual(laundry.start_dt.strftime("%H:%M"), "17:00")
        self.assertIsNotNone(laundry.actual_start)
        out = self.say("still on laundry", {"type": "outcome", "target": "laundry", "status": "started"})
        self.assertEqual(out, "Got it, Laundry is underway. The plan is unchanged.")  # already running: nothing moves
        self.assertEqual(laundry.start_dt.strftime("%H:%M"), "17:00")

    def test_done_words_win_over_starting_words(self):
        from thirties_core.brains.slm.brain import FINISHED_RE, STARTING_RE
        for text in ("flour order in, made the cutoff, starting on the bread", "sent the email, heading out now"):
            self.assertTrue(STARTING_RE.search(text) and FINISHED_RE.search(text), text)

    def test_a_reported_time_is_the_most_recent_one(self):
        set_debug_time(at("19:40"))
        self.say("dinner at 6:30", {"type": "add", "title": "Dinner", "start": "6:30 PM", "duration": "1 hour"})
        self.say("finished dinner at 7:30, started at 6:40", {"type": "outcome", "target": "dinner", "status": "done",
                                                               "started": "6:40", "finished": "7:30"})
        dinner = next(s for s in self.m.day_plan.spans if s.title == "Dinner")
        self.assertEqual(dinner.actual_start.strftime("%H:%M"), "18:40")  # this evening, not 6:40 this morning

    def test_a_question_about_one_list(self):
        from thirties_core.models import TaskItem
        self.brain.tasks = [TaskItem(id=f"h{i}", source_notebook="Tasks", title=t, is_checkbox_item=True,
                                     parent_note_title="Home", parent_note_id="n_home")
                            for i, t in enumerate(("Hang the shelf", "Fix the door"))]
        out = self.say("what's on my home list?", {"type": "question", "topic": "home list"})
        self.assertEqual(out, "On Home:\nHang the shelf\nFix the door")

    def test_a_long_list_is_listed_whole(self):
        from thirties_core.models import TaskItem
        titles = [f"Shelf job {n}" for n in range(15)]
        self.brain.tasks = [TaskItem(id=f"h{i}", source_notebook="Tasks", title=t, is_checkbox_item=True,
                                     parent_note_title="Home", parent_note_id="n_home") for i, t in enumerate(titles)]
        out = self.say("what's on my home list?", {"type": "question", "topic": "home list"})
        self.assertEqual(out, "On Home:\n" + "\n".join(titles))

    def test_calendar_events_need_no_checking_off(self):
        out = self.say("dentist done", {"type": "outcome", "target": "dentist", "status": "done"})
        self.assertEqual(out, "Dentist is on your calendar, so there's nothing to check off.")


class TestFromTheDaySim(unittest.TestCase):
    """Failures the day sim found on 0.0.1."""

    def setUp(self):
        set_debug_time(at("10:40"))
        self.addCleanup(set_debug_time, None)
        self.rt = FakeRuntime()
        self.sched = make_scheduler([event("show1", "15:00", "17:00", "School play", invite=True),
                                     event("show2", "19:30", "21:30", "School play", invite=True)])
        plan, pending = self.sched.build_day_plan(DAY)
        self.m = ConversationManager(plan, list(TASKS), pending, self.sched, active_notes=[],
                                     brain=None, inference_engine=None)
        self.brain = SlmBrain(self.m.tools, tasks=list(TASKS), runtime=self.rt)
        self.m.brain = self.brain
        self.m._load(None)

    def say(self, text, *parse):
        self.rt.parse_replies.append(actions(*parse))
        self.m.send_user_message(text)
        return self.m.last_raw_reply

    def shows(self):
        return [s for s in self.m.day_plan.spans if s.title == "School play"]

    def test_yes_answers_the_morning_offer_not_an_invite(self):
        y = DAY - timedelta(days=1)
        from tests.fixtures import TZ
        from datetime import datetime, time as _t
        from thirties_core.models import EventSpan, SpanCategory
        self.sched.state_db.upsert_span(EventSpan("br", "Message Riley about the book club",  # on a list: asked about
                                                  datetime.combine(y, _t(21, 30), TZ), datetime.combine(y, _t(21, 45), TZ),
                                                  SpanCategory.ACTIVITY, task_id="t2"))
        self.m.add_assistant_message(self.m.execute_tool("rollover_proposal", {}))
        out = self.say("yeah put that on today", {"type": "confirm"})
        self.assertNotIn("Rolled into today", out)  # nothing rolls by itself (carry.py)
        self.assertTrue(all(s.tentative for s in self.shows()))  # the invites are still unanswered

    def test_declining_both_invites_by_name(self):
        out = self.say("decline both School play invites, not going", {"type": "remove", "target": "School play"})
        self.assertTrue(out.startswith("Declined School play (3:00 PM and 7:30 PM): that time is free."), out)
        self.assertEqual(self.shows(), [])

    def test_tomorrow_when_the_parse_drops_the_day(self):
        out = self.say("what does tomorrow look like?", {"type": "question", "topic": "schedule"})
        self.assertNotIn("Here's today", out)


class ParityTestCase(SlmTestCase):
    """Joplin with a Today note, an errands list and the user's studio opening routine (a template, ticked there)."""

    STEPS = ["Feed the fish", "Make coffee", "Pack lunch", "Breakfast", "Make bed", "Shower", "Journal", "Brush teeth"]
    TITLES = {"n_today": "Today To-Do", "n1": "Errands/Admin", "n_routine": "Studio opening"}

    def setUp(self):
        super().setUp()
        from unittest.mock import MagicMock
        from thirties_core.lists import ListCatalog
        self.api = FakeJoplinAPI({"n_today": {"id": "n_today", "body": ""},
                                  "n1": {"id": "n1", "body": "- [ ] Hardware store help desk\n"},
                                  "n_routine": {"id": "n_routine", "body": "".join(f"- [x] {s}\n" for s in self.STEPS)}})
        joplin = MagicMock()
        joplin.api_client = self.api
        joplin.fetch_active_notes.side_effect = lambda: [
            {"id": nid, "title": self.TITLES[nid], "source_notebook": "1. Tasks", "body": n["body"]}
            for nid, n in self.api.notes.items()]
        self.m.tools.services.joplin = joplin
        self.sched.config.joplin.write_back, self.sched.config.joplin.api_token = True, "tok"
        catalog = ListCatalog(self.sched.state_db)
        catalog.set_role("n_today", "today", "Today To-Do")
        catalog.set_role("n1", "list", "Errands/Admin")
        catalog.set_role("n_routine", "routine", "Studio opening")
        self.sched.state_db.set_sync_meta(f"day_started:{DAY.isoformat()}", "done")  # this morning's reset ran

    def span(self, title):
        return next(s for s in self.m.day_plan.spans if s.title == title)


class TestParityWithGemini(ParityTestCase):
    """0.2: a Gemma user can do what a Gemini user can (today's list, urgency, item facts, routines)."""

    def test_put_things_on_todays_list(self):
        out = self.say("I want to get the hardware store help desk thing done, stick it on my list for today",
                       {"type": "today", "title": "hardware store help desk"})
        self.assertTrue(out.startswith("On today's plan: Hardware store help desk at "), out)  # a time at once
        self.assertEqual(self.api.notes["n_today"]["body"], "- [ ] Hardware store help desk\n")
        self.say("laundry at 7", {"type": "add", "title": "Laundry", "start": "7", "duration": "1 hour"})
        out = self.say("and put that on the list for today too", {"type": "today", "title": "that"})
        self.assertEqual(out, "Already on it: Laundry.")  # what's planned today is on Today already (Block 0)

    def test_an_invented_list_item_is_dropped(self):
        out = self.say("what a day", {"type": "today", "title": "Buy milk"})
        self.assertNotIn("Buy milk", self.api.notes["n_today"]["body"])
        self.assertNotIn("Added", out)

    def test_thats_not_urgent_names_the_item_just_planned(self):
        self.say("hardware store help desk at 5", {"type": "add", "title": "Hardware store help desk", "start": "5",
                                                  "duration": "30 min"})
        out = self.say("eh, that's not urgent", {"type": "urgency", "target": "that", "urgency": "now"})
        self.assertEqual(out, "Noted: 'Hardware store help desk' is whenever.")  # the words win over the model's field
        task = next(t for t in self.m.tools.services.tasks if t.id == "t1")
        self.assertEqual(task.urgency, "whenever")

    def test_urgency_on_a_near_match_asks_first(self):
        out = self.say("the hardware store call has to happen by friday",
                       {"type": "urgency", "target": "hardware store call", "day": "friday"})
        self.assertEqual(out, "Do you mean Hardware store help desk?")
        task = next(t for t in self.m.tools.services.tasks if t.id == "t1")
        self.assertFalse(task.due)  # nothing written on a near match
        out = self.say("yes", {"type": "confirm"})
        self.assertTrue(out.startswith("Noted: 'Hardware store help desk' is by"), out)
        self.assertEqual(task.due, "2026-10-16")

    def test_after_the_shower_is_kept_and_applied_now(self):
        from thirties_core.facts import SpanFacts
        self.say("walk at 5", {"type": "add", "title": "Walk", "start": "5", "duration": "30 min"})
        self.say("shower at 7", {"type": "add", "title": "Shower", "start": "7", "duration": "30 min"})
        out = self.say("oh the walk has to wait until after the shower",
                       {"type": "move", "target": "walk", "after": "shower"})  # a rule said as a move
        self.assertIn("Noted for Walk: after Shower.", out)
        line_with(out, "Walk", "7:30 PM", "8:00 PM")
        self.assertEqual(occupant(self.m.day_plan, "19:30"), "Walk")
        self.assertEqual(SpanFacts(self.sched.state_db).get(self.span("Walk").id).after, [self.span("Shower").id])

    def test_outside_things_wait_for_the_shower(self):
        self.say("walk at 5", {"type": "add", "title": "Walk", "start": "5", "duration": "30 min"})
        self.say("shower at 7", {"type": "add", "title": "Shower", "start": "7", "duration": "30 min"})
        out = self.say("remember, outdoor stuff only after the shower",
                       {"type": "remember", "text": "Outdoor stuff only after the shower"})
        line_with(out, "outside", "after Shower")
        self.assertEqual(occupant(self.m.day_plan, "19:30"), "Walk")
        self.assertIn("Outdoor stuff only after the shower", [n.text for n in self.m.tools.services.memory.notes()])

    def test_it_cant_move(self):
        from thirties_core.facts import SpanFacts
        self.say("fish food at 5", {"type": "add", "title": "Fish food", "start": "5", "duration": "15 min"})
        out = self.say("keep that one where it is, it can't move", {"type": "fact", "target": "that"})
        self.assertIn("Noted for Fish food", out)
        self.assertTrue(SpanFacts(self.sched.state_db).get(self.span("Fish food").id).anchored)

    def test_put_the_morning_routine_on_as_two_thirties(self):
        out = self.say("put my studio opening routine on", {"type": "routine", "title": "Studio opening routine"})
        self.assertTrue(out.startswith("Put Studio opening on the plan: 5:00 PM: Feed the fish, Make coffee, Pack "
                                       "lunch, Breakfast; 5:30 PM: Make bed, Shower, Journal, Brush teeth."), out)
        self.assertIn("It's on today's list too.", out)
        self.assertEqual(len([s for s in self.m.day_plan.spans if s.title in self.STEPS]), 8)
        self.assertTrue(self.api.notes["n_today"]["body"].startswith("- [ ] Studio opening\n    - [ ] Feed the fish"))
        self.assertEqual(self.api.notes["n_routine"]["body"], "".join(f"- [x] {s}\n" for s in self.STEPS))

    def test_a_routine_parsed_as_an_add_at_a_time(self):
        out = self.say("studio opening routine at 7 tonight, I'm off schedule",
                       {"type": "add", "title": "Studio opening routine", "start": "7"})
        self.assertIn("7:00 PM: Feed the fish", out)
        self.assertIn("7:30 PM: Make bed", out)
        self.assertNotIn("Studio opening routine", [s.title for s in self.m.day_plan.spans])  # never one item

    def test_the_routine_goes_on_the_way_it_did_last_time(self):
        from tests.fixtures import TZ
        from datetime import datetime, time as _t
        from thirties_core.models import EventSpan, SpanCategory
        y = DAY - timedelta(days=1)
        layout = {"Feed the fish": "09:00", "Make coffee": "09:00", "Pack lunch": "09:00", "Breakfast": "09:00",
                  "Make bed": "15:00", "Shower": "15:00", "Journal": "15:00", "Brush teeth": "15:00"}
        for i, (title, hhmm) in enumerate(layout.items()):
            h, m = (int(x) for x in hhmm.split(":"))
            start = datetime.combine(y, _t(h, m + (i % 4) * 5), TZ)
            self.sched.state_db.upsert_span(EventSpan(f"y{i}", title, start, start + timedelta(minutes=5),
                                                      SpanCategory.TASK))
        set_debug_time(at("08:10"))
        self.say("studio opening routine now please", {"type": "routine", "title": "studio opening routine"})
        # the morning set-up (routines.py) may already have put it on: either way, it's on the way it went last time
        placed = {s.title: s.start_dt for s in self.m.day_plan.spans if s.title in layout}
        from thirties_core.clock import thirty_of
        self.assertEqual({t: thirty_of(d).strftime("%H:%M") for t, d in placed.items()}, layout)
        set_debug_time(at("10:10"))  # the morning's thirty has passed: after work on a work day (B3's fallback)
        note = self.brain._routine_note("studio")
        parts = self.brain._routine_parts(note, self.STEPS, None)
        self.assertEqual([p["start"] for p in parts], ["4:00 PM", "4:30 PM"])
        self.m.tools.execute("remove_event", {"event": "Work"})  # a day off: the next free thirty, 3 PM kept
        parts = self.brain._routine_parts(note, self.STEPS, None)
        self.assertEqual([p["start"] for p in parts], ["10:30 AM", "3:00 PM"])


class TestGemmaLearnsRoutinePlacement(ParityTestCase):
    """0.2 stream K: a Gemma user's routine placement is learned like a Gemini user's (routines.py), so the next
    morning is set up the same way."""

    def book(self):
        from thirties_core.routines import RoutineBook
        return RoutineBook(self.sched.state_db).get("n_routine")

    def test_placing_it_at_a_time_is_learned(self):
        self.say("studio opening routine at 7 tonight", {"type": "add", "title": "Studio opening routine", "start": "7"})
        r = self.book()
        self.assertEqual([p["at"] for p in r.parts], ["19:00", "19:30"])
        self.assertEqual(r.placement_source, "learned")

    def test_the_stored_placement_is_used_and_a_missed_part_isnt_learned_as_usual(self):
        from thirties_core.routines import RoutineBook
        book = RoutineBook(self.sched.state_db)
        r = book.get("n_routine", "Studio opening")
        r.parts = [{"items": ["Feed the fish", "Make coffee"], "at": "09:00", "fallback": ""},
                   {"items": ["Pack lunch", "Breakfast", "Make bed", "Shower", "Journal", "Brush teeth"], "at": "20:00",
                    "fallback": ""}]
        r.placement_source = "learned"
        book.save(r)
        set_debug_time(at("10:10"))
        note = self.brain._routine_note("studio")
        parts = self.brain._routine_parts(note, self.STEPS, None)
        self.assertEqual(parts[1], {"start": "8:00 PM", "items": r.parts[1]["items"]})  # its own grouping, its time
        self.assertTrue(self.brain._routine_shifted)  # 9:00 has passed: today's stand-in
        self.brain._put_routine(note, None)
        self.assertEqual([p["at"] for p in self.book().parts], ["09:00", "20:00"])  # still where it usually goes

    def test_moving_a_step_by_itself_is_learned_but_not_inside_a_redraw(self):
        self.say("studio opening routine at 7 tonight", {"type": "add", "title": "Studio opening routine", "start": "7"})
        self.m.tools.user_message = "move the shower to 9"
        self.m.tools.execute("update_event", {"event": self.span("Shower").id, "start": "9:00 PM"})
        parts = {p["at"]: p["items"] for p in self.book().parts}
        self.assertEqual(parts["21:00"], ["Shower"])
        self.assertNotIn("Shower", parts["19:30"])
        from thirties_core import plan_log
        with plan_log.tool_call("redraw"):
            self.m.tools.execute("update_event", {"event": self.span("Journal").id, "start": "10:00 PM"})
        self.assertNotIn("22:00", {p["at"] for p in self.book().parts})

    def test_a_day_page_drag_is_learned(self):
        from thirties_core import plan_log
        self.say("studio opening routine at 7 tonight", {"type": "add", "title": "Studio opening routine", "start": "7"})
        with plan_log.caused_by("Day page"):
            self.m.execute_tool("update_event", {"event": self.span("Feed the fish").id, "start": "6:30 PM"})
        self.assertEqual({p["at"]: p["items"] for p in self.book().parts}["18:30"], ["Feed the fish"])


class TestHelpersForGemma(ParityTestCase):
    """ROADMAP C3 and "After 0.1" 2: separate the requests, parse each, check nothing was lost."""

    def test_each_request_is_parsed_on_its_own(self):
        self.rt.parse_replies.extend([actions({"type": "move", "target": "work", "end": "4:30"}),
                                      actions({"type": "add", "title": "Reading", "start": "7", "duration": "1 hour"})])
        self.m.send_user_message("work ran until 4:30, and put reading at 7 for an hour")
        out = self.m.last_raw_reply
        self.assertIn("Work now ends at 4:30 PM.", out)
        self.assertIn("Added Reading: 7:00 PM – 8:00 PM", out)
        asked = [s.split('Message: "')[1] for s in self.rt.parse.seen[-2:]]
        self.assertEqual(asked, ['work ran until 4:30"', 'put reading at 7 for an hour"'])

    def test_a_part_nothing_covered_is_retried_then_asked_about(self):
        self.rt.parse_replies.extend([actions({"type": "chat"}),
                                      actions({"type": "add", "title": "Reading", "start": "7", "duration": "1 hour"}),
                                      actions({"type": "chat"})])  # the retry of the lost part
        self.m.send_user_message("move the budget review to thursday, and put reading at 7 for an hour")
        out = self.m.last_raw_reply
        self.assertIn("Added Reading", out)
        self.assertTrue(out.endswith('I didn\'t catch what to do about "move the budget review to thursday". Could '
                                     'you say that part again?'), out)
        self.assertEqual(len(self.rt.parse.seen), 3)  # two requests, then the lost one again on its own

    def test_a_lost_part_found_by_the_retry_is_done(self):
        self.rt.parse_replies.extend([actions({"type": "add", "title": "Reading", "start": "7", "duration": "1 hour"}),
                                      actions({"type": "move", "target": "work", "end": "4:30"})])
        self.brain.SPLIT_REQUESTS = False  # the old one-shot parse, which dropped the work change
        self.m.send_user_message("put reading at 7 for an hour and work ran until 4:30")
        out = self.m.last_raw_reply
        self.assertIn("Added Reading", out)
        self.assertIn("Work now ends at 4:30 PM.", out)

    def test_a_reminder_doesnt_swallow_the_other_request(self):
        self.say("dinner at 7", {"type": "add", "title": "Dinner", "start": "7", "duration": "1 hour"})
        self.rt.parse_replies.extend([actions({"type": "add", "title": "Call mom"}),
                                      actions({"type": "move", "target": "dinner", "start": "8"})])
        self.m.send_user_message("remind me tomorrow at 9 to call mom, and push dinner to 8")
        out = self.m.last_raw_reply
        self.assertIn("Call mom", out)
        self.assertIn("Moved Dinner to 8:00 PM – 9:00 PM.", out)

    def test_dinner_with_a_book_alongside_is_one_dinner(self):
        out = self.say("Dinner at 7, cooking and eating, listening to The Copper Atlas",
                       {"type": "add", "title": "Dinner", "start": "7", "duration": "1 hour"},
                       {"type": "add", "title": "Cooking and eating"},
                       {"type": "add", "title": "Listening to The Copper Atlas"})
        titles = sorted(s.title for s in self.m.day_plan.spans if not s.is_envelope and s.source != "calendar")
        self.assertEqual(titles, ["Dinner", "The Copper Atlas"], out)
        book = self.span("The Copper Atlas")
        self.assertEqual((book.start_dt, book.end_dt), (self.span("Dinner").start_dt, self.span("Dinner").end_dt))

    def test_low_energy_offers_one_lighter_plan_applied_on_sure(self):
        self.say("grant report at 7", {"type": "add", "title": "Write the grant report", "start": "7",
                                        "duration": "1 hour"})
        self.say("call mom at 8:30", {"type": "add", "title": "Call mom", "start": "8:30", "duration": "30 min"})
        out = self.say("ugh I'm wiped", {"type": "energy", "level": 1})
        # a later day this week by fit, never tomorrow by itself (not_today.py)
        self.assertEqual(out, "Noted that you're low on energy. For a lighter rest of today, I'd move these to "
                              "Saturday:\n- Write the grant report (7:00 PM)\nOkay?")
        out = self.say("sure", {"type": "chat"})
        self.assertTrue(out.startswith("Moved to Saturday: Write the grant report. Go easy on yourself."), out)
        titles = [s.title for s in self.m.day_plan.spans]
        self.assertNotIn("Write the grant report", titles)
        self.assertIn("Call mom", titles)
        later = self.m.tools.plan_for("saturday")
        self.assertIn("Write the grant report", [s.title for s in later.spans])

    def easy_task(self):
        bank = TaskItem(id="t7", source_notebook="1. Tasks", title="Call the bank", parent_note_title="Errands/Admin",
                        parent_note_id="n1", is_checkbox_item=True)
        self.brain.tasks.append(bank)

    def test_you_pick_when_tired_picks_easy_things(self):
        self.easy_task()
        out = self.say("I'm fried, you pick something for tonight", {"type": "energy", "level": 1})
        self.assertIn("Call the bank", out)
        self.assertIn("Call the bank", [s.title for s in self.m.day_plan.spans])  # "you pick": made, not asked
        for hard in ("Fix the media server", "Write birthday cards", "Text search for The Acme brochure"):
            self.assertNotIn(hard, out)

    def test_ideas_when_tired_are_one_easy_plan_to_say_yes_to(self):
        self.easy_task()
        out = self.say("I'm beat. any ideas for tonight?", {"type": "suggest", "topic": "tonight"})
        self.assertTrue(out.startswith("Here's an easy plan:"), out)
        self.assertTrue(out.endswith("Want it?"), out)
        self.assertNotIn("say the number", out)
        out = self.say("sure", {"type": "confirm"})
        self.assertIn("Added Call the bank", out)


if __name__ == "__main__":
    unittest.main()


class TestPipelineGaps(SlmTestCase):
    """The frictions the first pipeline study found (invented examples)."""

    def test_tool_text_meant_for_the_model_never_reaches_the_person(self):
        error = ("Procreate sketching, 9:00 – 10:30 is already planned. To move it, use update_event with that id; "
                 "to plan a second session as well, add it with again=true.")
        self.assertEqual(SlmBrain._humane(error), "Procreate sketching, 9:00 – 10:30 is already planned.")

    def test_both_or_all_of_those_means_the_items_just_asked_about(self):
        self.say("walk at 7", {"type": "add", "title": "Walk", "start": "7", "duration": "30 min"})
        self.say("dishes at 8", {"type": "add", "title": "Dishes", "start": "8", "duration": "30 min"})
        self.m.brain.messages.append({"role": "assistant", "content": "Before bed: did Walk and Dishes happen?"})
        out = self.say("both happened", {"type": "outcome", "target": "both", "status": "done"})
        done = {s.title for s in self.m.tools.day_plan.spans if s.status.value == "done"}
        self.assertTrue({"Walk", "Dishes"} <= done, out)
        self.assertNotIn("both is done", out.lower())

    def test_a_tie_asks_one_question(self):
        self.say("kestrel icons at 7", {"type": "add", "title": "Kestrel icon concepts", "start": "7",
                                        "duration": "30 min"})
        self.say("kestrel deck at 8", {"type": "add", "title": "Kestrel presentation deck", "start": "8",
                                       "duration": "30 min"})
        out = self.say("kestrel is done", {"type": "outcome", "target": "kestrel", "status": "done"})
        self.assertTrue(out.startswith("Which one: "), out)

    def test_talk_isnt_sent_back_as_a_request(self):
        self.brain._unclear = ["going to sleep soon", "my head is pounding"]
        self.assertEqual(self.brain._unclear_note(), "")
        self.brain._unclear = ["the blue one", "can you sort the blue one"]  # only the request is asked about
        self.assertIn("say that part again", self.brain._unclear_note())

    def test_a_stated_window_is_kept(self):
        out = self.say("add laundry between 7 and 9 pm", {"type": "add", "title": "Laundry"})
        laundry = next(s for s in self.m.tools.day_plan.spans if s.title == "Laundry")
        self.assertTrue(at("19:00") <= laundry.start_dt and laundry.end_dt <= at("21:00"), (out, laundry.start_dt))


class TestPipelineGapsRound2(SlmTestCase):
    """The second study round's frictions (invented examples)."""

    def test_narration_is_taken_in_not_sent_back(self):
        self.brain._unclear = ["Heading out now, will check in when I'm at the cafe!", "Tool chest is organized."]
        self.assertEqual(self.brain._unclear_note(), "")

    def test_done_in_one_clause_and_starting_in_another(self):
        self.assertFalse(SlmBrain._just_starting("Bills are paid, starting on the garage now", "Bills"))
        self.assertTrue(SlmBrain._just_starting("Starting on the bills now", "Bills"))

    def test_an_item_already_on_the_plan_isnt_an_error(self):
        self.say("rest at 7", {"type": "add", "title": "Rest break", "start": "7", "duration": "30 min"})
        out = self.say("add a rest break at 7", {"type": "add", "title": "Rest break", "start": "7",
                                                 "duration": "30 min"})
        self.assertNotIn("couldn't", out.lower())

    def test_a_tool_message_keeps_its_fact_and_speaks_to_you(self):
        self.assertEqual(SlmBrain._humane("Plumber window is on the user's calendar; change it there."),
                         "Plumber window is on your calendar; change it there.")

    def test_the_first_message_is_the_morning_so_no_second_one_comes_later(self):
        from thirties_core import morning
        db = self.sched.state_db
        db.set_sync_meta(morning.done_key(self.m.day_plan.target_date), "")
        self.say("morning! walk at 7", {"type": "add", "title": "Walk", "start": "7", "duration": "30 min"})
        self.assertTrue(morning.is_done(db, self.m.day_plan.target_date))
