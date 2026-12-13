"""What the user is told about where the day stands: missed items, the status line, the schedule (0.2 items 21-22)."""

import unittest
from datetime import timedelta

from thirties_core.clock import format_clock
from tests.fixtures import DAY, at, line_with, make_scheduler
from tests.test_conversation import reply
from thirties_core.astronomy import set_debug_time
from thirties_core.conversation import ConversationManager
from thirties_core.inference import MockInferenceEngine
from thirties_core.memory import CheckinMutes
from thirties_core.messages import (MissedTracker, banner_text, drop_repeat_checkins, item_lines, labeled_list,
                                    missed_items, missed_lines, place_schedule, render_schedule, status_line)
from thirties_core.models import EventSpan, SpanCategory, SpanStatus


def span(sid, title, start, end, status=SpanStatus.PLANNED):
    s = EventSpan(sid, title, at(start), at(end), SpanCategory.ACTIVITY)
    s.status = status
    return s


class MessagesCase(unittest.TestCase):

    def setUp(self):
        set_debug_time(at("10:10"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        for s in (span("k", "Feed the fish", "09:00", "09:05"), span("c", "Make coffee", "09:05", "09:10"),
                  span("w", "Pack lunch", "09:10", "09:15", SpanStatus.DONE), span("t", "Make bed", "09:30", "09:45"),
                  span("t2", "Make bed", "09:45", "09:55"), span("s", "Shower", "10:00", "10:05"),
                  span("p", "Journal", "10:05", "10:25"), span("l", "Lunch", "12:00", "13:00"),
                  span("d", "Dinner", "17:00", "18:00"), span("b", "Book", "17:00", "18:00")):
            self.sched.state_db.upsert_span(s)
        self.plan = self.sched.build_day_plan(DAY)[0]

    def manager(self, engine=None):
        from tests.fixtures import morning_sent
        morning_sent(self.sched.state_db)  # an ordinary turn: the morning went out already
        plan, pending = self.sched.build_day_plan(DAY)
        return ConversationManager(plan, [], pending, self.sched, inference_engine=engine or MockInferenceEngine(),
                                   active_notes=[])


class TestMissed(MessagesCase):

    def test_missed_excludes_the_current_block_and_done_items_and_lists_a_title_once(self):
        titles = [s.title for s in missed_items(self.plan, at("10:10"))]
        self.assertEqual(titles, ["Feed the fish", "Make coffee", "Make bed"])  # not Shower/Journal: still in that block
        self.assertEqual(missed_lines(missed_items(self.plan, at("10:10"))),
                         ["- Feed the fish", "- Make coffee", "- Make bed"])  # one per line (10-30)

    def test_an_item_counts_once_its_block_is_over(self):
        self.assertNotIn("Shower", [s.title for s in missed_items(self.plan, at("10:29"))])
        self.assertIn("Shower", [s.title for s in missed_items(self.plan, at("10:30"))])

    def test_the_tracker_says_when_something_new_fell_behind(self):
        tracker = MissedTracker(self.sched.state_db)
        missed = missed_items(self.plan, at("10:10"))
        self.assertTrue(tracker.anything_new(at("10:10"), missed))
        tracker.mark(at("10:10"), missed)
        self.assertFalse(tracker.anything_new(at("10:20"), missed))
        self.assertTrue(tracker.anything_new(at("10:30"), missed_items(self.plan, at("10:30"))))  # Shower, Journal
        self.assertTrue(tracker.anything_new(at("10:10", 1), missed))  # a new day starts over

    def test_labeled_list_formats_plain_lines(self):
        self.assertEqual(item_lines(["Draft agenda", "Send slides"]), "Draft agenda\nSend slides")
        self.assertEqual(labeled_list("Not reported yet:", ["Draft agenda", "Send slides"]),
                         "Not reported yet:\nDraft agenda\nSend slides")
        self.assertEqual(labeled_list("Not reported yet:", []), "")

    def test_banner_text_joins_labeled_lists_with_commas(self):
        self.assertEqual(banner_text("🔔 2:00 PM:\nDraft agenda\nSend slides"),
                         "🔔 2:00 PM: Draft agenda, Send slides")
        self.assertEqual(
            banner_text("⏰ Design review at 3:00 PM.\n\nNot reported yet:\nDraft agenda\nSend slides"),
            "⏰ Design review at 3:00 PM.\n\nNot reported yet: Draft agenda, Send slides",
        )
        self.assertEqual(
            banner_text("🔔 5:00 PM: Collect the parcels\nTwo boxes, ask at the desk"),
            "🔔 5:00 PM: Collect the parcels\nTwo boxes, ask at the desk",
        )


class TestStatusAndSchedule(MessagesCase):

    def test_status_line_names_the_block_and_what_is_in_it(self):
        self.assertEqual(status_line(self.plan, at("10:10")), "You're in the 10:00 AM block: Shower, then Journal.")
        self.assertEqual(status_line(self.plan, at("15:10")), "You're in the 3:00 PM block: Work (until 4:00 PM).")

    def test_status_says_until_only_when_the_next_thing_doesnt_follow_on(self):
        self.assertEqual(status_line(self.plan, at("12:10")), "You're in the 12:00 PM block: Lunch (until 1:00 PM).")
        self.assertEqual(status_line(self.plan, at("12:10"), next_start=at("13:00")),
                         "You're in the 12:00 PM block: Lunch.")  # 10-29: superfluous before the next item

    def test_schedule_reads_from_now_with_the_missed_right_under_the_status(self):
        text = render_schedule(self.plan, at("10:10"))
        lines = text.splitlines()
        self.assertEqual(lines[:6], ["You're in the 10:00 AM block: Shower, then Journal.", "", "Not marked yet:",
                                     "Feed the fish", "Make coffee", "Make bed"])  # its own section, plain lines
        self.assertNotIn("9:00", text)  # 10-26: only what is from the current block on
        self.assertIn("5:00 PM – Dinner + Book", lines)  # things at the same time: one entry
        # on top of Work, which the status says runs until 4
        self.assertIn(f"{format_clock(at('12:00'))} – Lunch (until {format_clock(at('13:00'))})", lines)

    def test_the_whole_day_when_asked(self):
        text = render_schedule(self.plan, at("10:10"), whole_day=True)
        self.assertIn("The whole day:", text)
        self.assertIn("Feed the fish", text.split("The whole day:")[1])

    def test_another_day_is_the_whole_day_without_a_status(self):
        text = render_schedule(self.plan, None, label="tomorrow")
        self.assertTrue(text.startswith("Here's tomorrow:"))
        self.assertNotIn("You're in", text)


class TestPlacing(unittest.TestCase):

    CANON = "You're in the 10:00 AM block: Shower.\n\n- 10:30 – Work\n- 12:00 – Work + Lunch"

    def test_the_models_own_rows_are_replaced_by_the_canonical_layout(self):
        model = "Here's the rest of today:\n- 10:30 AM – Work (until 12:00)\n- 12:00 – Lunch\n\nAnything else?"
        self.assertEqual(place_schedule(model, self.CANON),
                         "Here's the rest of today:\n" + self.CANON + "\n\nAnything else?")

    def test_a_reply_without_rows_gets_the_schedule_at_the_end(self):
        self.assertEqual(place_schedule("Moved lunch.", self.CANON), "Moved lunch.\n\n" + self.CANON)

    def test_the_models_own_status_and_missed_list_go_too(self):
        model = ("You're in the 10:00 block: Shower.\nNot marked yet:\n- Make coffee\n- Breakfast\n\n"
                 "- 10:30 – Work\n\nAnything else?")
        self.assertEqual(place_schedule(model, self.CANON), self.CANON + "\n\nAnything else?")

    def test_a_reply_that_copied_it_is_left_alone(self):
        self.assertEqual(place_schedule("Sure:\n" + self.CANON, self.CANON), "Sure:\n" + self.CANON)


class TestRepeatCheckins(unittest.TestCase):

    def test_a_question_about_items_already_shown_is_dropped(self):
        missed = [span("c", "Make coffee", "09:05", "09:10"), span("b", "Breakfast", "09:10", "09:30")]
        out, asked = drop_repeat_checkins("Logged Journal! Did you get to Make coffee or Breakfast?", missed,
                                          {"make coffee", "breakfast"})
        self.assertEqual((out, asked), ("Logged Journal!", []))

    def test_a_first_question_stays_and_is_remembered(self):
        missed = [span("c", "Make coffee", "09:05", "09:10")]
        out, asked = drop_repeat_checkins("Logged Journal! Did you get to Make coffee?", missed, set())
        self.assertEqual((out, asked), ("Logged Journal! Did you get to Make coffee?", ["Make coffee"]))

    def test_other_questions_stay(self):
        missed = [span("c", "Make coffee", "09:05", "09:10")]
        out, _ = drop_repeat_checkins("Want me to move Make coffee to 11?", missed, {"make coffee"})
        self.assertEqual(out, "Want me to move Make coffee to 11?")


class TestInTheConversation(MessagesCase):

    def test_show_schedule_is_laid_out_by_python_and_counts_as_shown(self):
        engine = MockInferenceEngine([reply('CALL look {"show_schedule": true}'),
                                      reply("Here you go:\n- 10:00 – Shower\n- 12:00 – Lunch\nAnything else?")])
        manager = self.manager(engine)
        out = manager.send_user_message("what's left?")
        line_with(out, "Now:", "Shower, then Journal")  # where the user is, from the plan, not the model
        line_with(out.split("Not marked yet")[1], "Feed the fish")
        self.assertIn("\n\nNot marked yet", out)  # its own section, a blank line above
        self.assertTrue(out.startswith("Anything else?"), out)  # the model's own words; its rows and their intro go
        self.assertTrue(out.endswith("Make bed"), out)  # Python's view, under the model's words
        self.assertNotIn("10:00 – Shower", out)
        self.assertFalse(MissedTracker(self.sched.state_db).anything_new(at("10:10"), missed_items(self.plan, at("10:10"))))

    def test_muted_items_are_not_missed(self):
        CheckinMutes(self.sched.state_db).mute(at("23:00"), "k")
        from thirties_core.messages import missed_for
        manager = self.manager()
        self.assertNotIn("Feed the fish", [s.title for s in missed_for(manager.tools, at("10:10"))])

    def test_the_prompt_says_where_the_user_is_and_whats_been_shown(self):
        manager = self.manager()
        prompt = manager.brain.build_system_prompt()
        self.assertIn("## NOW", prompt)
        self.assertIn("10:10", prompt)
        self.assertIn("Not marked yet:", prompt)


class TestItemHistory(MessagesCase):

    def test_what_is_recorded_and_nothing_made_up(self):
        manager = self.manager()
        out = manager.execute_tool("item_history", {"item": "Lunch"})
        self.assertIn("Lunch: 12:00 PM – 1:00 PM, planned.", out)
        line_with(out, "Lunch", "added", "12:00 PM", "1:00 PM", "background")  # stored with no cause
        with self.sched.state_db._get_connection() as conn:
            conn.execute("DELETE FROM plan_changes")
        out = manager.execute_tool("item_history", {"item": "Lunch"})
        self.assertIn("say you don't know", out)

    def test_list_writes_and_what_was_said(self):
        from thirties_core.joplin_writeback import WriteLog
        WriteLog(self.sched.state_db).record({"op": "complete", "note_id": "n1", "title": "Lunch",
                                              "_turn": "[telegram] had lunch"}, "Today", True,
                                             before="- [ ] Lunch", after="- [x] Lunch")
        engine = MockInferenceEngine([reply("Logged.")])
        manager = self.manager(engine)
        manager.send_user_message("lunch was great")
        out = manager.execute_tool("item_history", {"item": "Lunch"})
        line_with(out, "'complete'", "Today", "ok", "[telegram] had lunch")
        self.assertIn('the user said "lunch was great"', out)

    def test_thirties_own_checks_are_never_what_the_user_said(self):
        from thirties_core.memory import ConversationStore
        store = ConversationStore(self.sched.state_db)
        conv = store.create(DAY)
        conv.messages = [{"role": "user", "hidden": True, "at": at("09:00").isoformat(),
                          "content": "[System check, not from the user] Plan the free time; Lunch is at noon."},
                         {"role": "user", "at": at("09:20").isoformat(),
                          "content": "[System check, not from the user] Your reply mentions Lunch."},
                         {"role": "user", "at": at("09:30").isoformat(), "content": "make lunch a long one"}]
        store.save(conv)
        out = self.manager().execute_tool("item_history", {"item": "Lunch"})
        self.assertIn('the user said "make lunch a long one"', out)
        self.assertNotIn("System check", out)


if __name__ == "__main__":
    unittest.main()


class TestOnlyYourEventsInTheTextSchedule(unittest.TestCase):
    """Someone else's events (a show-only calendar) are never in the schedule text sent in chat or Telegram,
    neither in the rows nor in "You're in the … block"."""

    def test_a_show_only_event_is_left_out(self):
        from thirties_core.messages import render_schedule
        from thirties_core.models import EventSpan, SpanCategory
        from tests.fixtures import DAY, at, make_scheduler
        sched = make_scheduler()
        sched.state_db.upsert_span(EventSpan("cp", "Choir practice", at("13:00"), at("14:00"), SpanCategory.CALENDAR,
                                             source="calendar", shown_only=True))
        sched.state_db.upsert_span(EventSpan("pc", "Pottery class", at("13:30"), at("14:30"), SpanCategory.ACTIVITY))
        plan = sched.build_day_plan(DAY)[0]
        for now in (at("13:10"), at("09:00")):
            text = render_schedule(plan, now, whole_day=True)
            self.assertNotIn("Choir practice", text)
            self.assertIn("Pottery class", text)
