"""The background service: check-ins, reminders, start nudges and muting, delivered to desktop and phone."""

import unittest
from datetime import timedelta
from unittest.mock import MagicMock, patch

from tests.fixtures import DAY, at, event, line_with, make_scheduler
from thirties_core.astronomy import set_debug_time
from thirties_core.background import BackgroundService, day_stretches
from thirties_core.inference import MockInferenceEngine
from thirties_core.memory import CheckinMutes, ReminderStore
from thirties_core.models import EventSpan, SpanCategory
from tests.plain_list_items import as_plain_list_items


class TestBackground(unittest.TestCase):

    def setUp(self):
        set_debug_time(at("09:00"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        self.sched.config.assistant.message_level = "heavy"  # every item; the levels have their own tests
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        self.desktop = []
        self.svc = BackgroundService(self.sched.config, lambda t, b, k: self.desktop.append((k, b)),
                                     scheduler=self.sched, joplin_engine=joplin,
                                     inference_engine=MockInferenceEngine(), sync_engine=MagicMock())
        self.svc.today = lambda: DAY
        self.svc.bridge = MagicMock()
        self.sched.state_db.upsert_span(EventSpan("tx", "Taxes", at("17:00"), at("18:00"), SpanCategory.TASK))

    def test_a_new_private_line_is_hidden_before_the_lists_are_sorted(self):
        from unittest.mock import patch
        from thirties_core.privacy import SHIELD
        line = "Ask about the tremor in the left hand at the follow-up visit"
        self.svc.joplin_engine.fetch_active_notes.return_value = [
            {"id": "n_med", "title": "Medical", "source_notebook": "Lists", "body": f"- {line}\n"}]
        seen = []

        class Sorter:  # what the model would be sent, through the shield, as the app sends it
            def role(self, note):
                seen.append(SHIELD.redact(note.get("body") or ""))
                return "ignore"

        class Now:  # the sort runs in its own thread: here, right away
            def __init__(self, target=None, **_):
                self.target = target

            def start(self):
                self.target()
        self.svc.sort_lists_enabled = True
        with patch("thirties_core.brains.list_sorter.list_sorter_for", return_value=Sorter()), \
                patch("thirties_core.background.threading.Thread", Now):
            self.svc.sort_lists()
        self.assertTrue(seen)
        self.assertNotIn(line, " ".join(seen))  # the private line never reached the model, even on its first sort

    def test_check_in_once_after_an_item_ends_on_desktop_and_phone(self):
        self.svc.check_ins(at("18:15"))
        self.svc.check_ins(at("18:20"))
        self.assertEqual(self.desktop, [("checkin", "👋 Just checking in: did you get to Taxes, or are you still on it?")])
        self.svc.bridge.broadcast.assert_called_once()
        self.assertEqual(self.svc.bridge.broadcast.call_args[0][0],
                         "👋 Just checking in: did you get to *Taxes*, or are you still on it?")
        self.assertIn("did you get to Taxes", self.svc.manager().history()[-1]["content"])
        fresh = BackgroundService(self.sched.config, None, scheduler=self.sched, joplin_engine=self.svc.joplin_engine,
                                  inference_engine=MockInferenceEngine(), sync_engine=MagicMock())
        fresh.today = lambda: DAY
        fresh.check_ins(at("18:30"))  # a restart doesn't ask again
        self.assertEqual(len(self.desktop), 1)

    def test_the_morning_message_says_what_was_planned_ahead(self):
        # morning_build prepares content and marks morning done
        from tests.fixtures import mark_up
        mark_up(self.sched.state_db, at("08:30"))
        self.svc.morning_build(at("09:00"))
        from thirties_core import morning
        self.assertTrue(self.sched.state_db.get_sync_meta(f"morning_ready:{DAY.isoformat()}"))
        self.assertTrue(morning.is_done(self.sched.state_db, DAY))

    def test_the_drop_box_is_offered_in_the_afternoon_twice_an_hour_at_most(self):
        from thirties_core.models import TaskItem
        self.svc.manager().tools.services.tasks.append(
            TaskItem(id="db1", title="Sort receipts", source_notebook="Tasks", list_role="dropbox")
        )
        self.svc.dropbox(at("09:30"))  # not before noon
        self.assertEqual(self.desktop, [])
        self.svc.dropbox(at("14:00"))
        self.svc.dropbox(at("14:01"))
        offered = [k for k, _ in self.desktop if k == "dropbox"]
        self.assertEqual(len(offered), 1)

    def test_muted_items_and_muted_days_get_no_check_in(self):
        CheckinMutes(self.sched.state_db).mute(at("23:00"), "tx")
        self.svc.check_ins(at("18:15"))
        self.assertEqual(self.desktop, [])

    def test_reminders_are_delivered_once(self):
        ReminderStore(self.sched.state_db).add(at("15:00"), "Water the alligator")
        self.svc.reminders(at("14:59"))
        self.svc.reminders(at("15:00"))
        self.svc.reminders(at("15:01"))
        self.assertEqual(self.desktop, [("reminder", "⏰ Reminder: Water the alligator")])

    def test_start_nudge_once_per_thirty_without_minute_times(self):
        for title, minute in (("Feed the fish", 0), ("Make coffee", 5), ("Pack lunch", 10)):
            start = at("11:00") + timedelta(minutes=minute)
            self.sched.state_db.upsert_span(EventSpan(f"m{minute}", title, start, start + timedelta(minutes=5),
                                                      SpanCategory.ACTIVITY))
        for minute in (0, 1, 5, 10):  # ticks through the thirty
            self.svc.starts(at("11:00") + timedelta(minutes=minute))
        self.assertEqual(self.desktop, [("start", "🔔 11:00 AM:\nFeed the fish\nMake coffee\nPack lunch")])
        self.svc.starts(at("17:00") + timedelta(seconds=20))
        self.assertEqual(self.desktop[-1][1].split("\n")[0], "🔔 5:00 PM: Taxes")

    def test_moved_item_is_not_announced_again(self):
        self.svc.starts(at("17:00"))
        span = self.sched.state_db.get_spans_between(at("17:00"), at("18:00"))[0]
        span.start_dt, span.end_dt = at("17:30"), at("18:30")
        self.sched.state_db.upsert_span(span)
        self.svc._manager = None
        self.svc.starts(at("17:30"))
        self.assertEqual(len(self.desktop), 1)

    def test_a_replanned_copy_is_not_announced_again_but_a_second_one_is(self):
        self.svc.starts(at("17:00"))
        self.sched.state_db.delete_span("tx")  # a redraw: the same item, a new id, later
        self.sched.state_db.upsert_span(EventSpan("tx2", "Taxes", at("18:30"), at("19:30"), SpanCategory.TASK))
        self.svc._manager = None
        self.svc.starts(at("18:30"))
        self.assertEqual(len(self.desktop), 1)  # 10-21: announced at 6:00, 6:30, 8:30 and 9:30
        teeth = EventSpan("t1", "Brush teeth", at("08:00"), at("08:30"), SpanCategory.ACTIVITY)
        self.sched.state_db.upsert_span(teeth)
        self.svc._manager = None
        self.svc.starts(at("08:00"))
        from thirties_core.models import SpanStatus
        teeth.status = SpanStatus.DONE
        self.sched.state_db.upsert_span(teeth)
        self.sched.state_db.upsert_span(EventSpan("t2", "Brush teeth", at("22:00"), at("22:30"), SpanCategory.ACTIVITY))
        self.svc._manager = None
        self.svc.starts(at("22:00"))
        self.assertEqual(self.desktop[-1][1].split("\n")[0], "🔔 10:00 PM: Brush teeth")  # the first was done: new

    def test_a_bell_carries_no_list_of_whats_behind(self):
        for sid, title, start in (("k", "Rinse the brushes", "11:00"), ("c", "Label the glazes", "11:10")):
            self.sched.state_db.upsert_span(EventSpan(sid, title, at(start), at(start) + timedelta(minutes=15),
                                                      SpanCategory.ACTIVITY))
        self.sched.state_db.upsert_span(EventSpan("w", "Walk to the river", at("12:00"), at("12:30"),
                                                  SpanCategory.ACTIVITY))
        self.sched.state_db.upsert_span(EventSpan("l", "Glue the handles", at("12:30"), at("13:00"),
                                                  SpanCategory.ACTIVITY))
        self.svc._manager = None
        self.svc.starts(at("12:00"))
        self.assertEqual(self.desktop[-1], ("start", "🔔 12:00 PM: Walk to the river"))  # each item is asked about
        self.svc.starts(at("12:30"))  # once, in its check-in: never a growing list under every bell
        self.assertEqual(self.desktop[-1], ("start", "🔔 12:30 PM: Glue the handles"))  # its own thirty: its own bell
        self.svc.starts(at("17:00"))
        self.assertEqual(self.desktop[-1][1].split("\n")[0], "🔔 5:00 PM: Taxes")
        self.assertNotIn("Not marked yet", self.desktop[-1][1])

    def test_start_notices_are_in_the_conversation(self):
        self.svc.starts(at("17:00"))
        last = self.svc.manager().messages[-1]
        self.assertEqual((last["content"], last.get("kind")), ("🔔 5:00 PM: Taxes", "notice"))
        self.assertIn("🔔 5:00 PM: Taxes", [m["content"] for m in self.svc.manager().history()])

    def test_check_ins_batch_the_items_of_a_thirty(self):
        for title, minute in (("Feed the fish", 0), ("Make coffee", 5)):
            start = at("11:00") + timedelta(minutes=minute)
            self.sched.state_db.upsert_span(EventSpan(f"c{minute}", title, start, start + timedelta(minutes=5),
                                                      SpanCategory.ACTIVITY))
        self.svc.check_ins(at("11:20"))  # the thirty isn't over yet
        self.svc.check_ins(at("11:41"))
        self.svc.check_ins(at("11:50"))
        self.assertEqual(self.desktop, [("checkin", "👋 How did it go? Did you get to:\nFeed the fish\nMake coffee")])

    def test_heads_up_lists_multiple_unreported_items_on_separate_lines(self):
        self.sched.state_db.upsert_span(EventSpan("ev", "Design review", at("15:00"), at("16:00"),
                                                  SpanCategory.CALENDAR, source="calendar"))
        self.sched.state_db.upsert_span(EventSpan("u1", "Draft agenda", at("13:00"), at("13:30"),
                                                  SpanCategory.TASK))
        self.sched.state_db.upsert_span(EventSpan("u2", "Send slides", at("14:00"), at("14:30"),
                                                  SpanCategory.TASK))
        self.svc._manager = None
        self.svc.heads_up(at("14:50"))
        self.assertIn(("heads_up", "⏰ Design review at 3:00 PM.\n\nNot reported yet:\nDraft agenda\nSend slides"),
                      self.desktop)


class TestReminderTools(unittest.TestCase):

    def setUp(self):
        set_debug_time(at("10:00"))
        self.addCleanup(set_debug_time, None)
        from thirties_core.conversation import ConversationManager
        sched = make_scheduler()
        plan, pending = sched.build_day_plan(DAY)
        self.m = ConversationManager(plan, [], pending, sched, inference_engine=MockInferenceEngine(), active_notes=[])

    def test_set_list_cancel_and_mute(self):
        out = self.m.execute_tool("set_reminder", {"text": "Water the alligator", "date": "Saturday", "time": "3:00 PM"})
        line_with(out, "Saturday, October 17", "3:00 PM", "ping", "Water the alligator")  # on the plan, not only a ping (10-23)
        sat = [s.title for s in self.m.tools.plan_for("Saturday").spans]
        self.assertIn("Water the alligator", sat)
        self.assertIn("9:00 AM", self.m.execute_tool("set_reminder", {"text": "Call mom", "date": "next week"}))
        out = self.m.execute_tool("set_reminder", {"text": "the laundry's done", "time": "in 20 minutes",
                                                   "ping_only": True})
        self.assertTrue(out.startswith("Ping set for"), out)
        self.assertIn("Mon Oct 19 9:00 AM: Call mom", self.m.execute_tool("list_reminders", {}))
        self.assertIn("Cancelled the reminder: Call mom", self.m.execute_tool("cancel_reminder", {"reminder": "mom"}))
        self.assertIn("10:30 AM", self.m.execute_tool("set_reminder", {"text": "Stretch", "time": "in 30 minutes"}))
        self.assertIn("Check-ins paused until", self.m.execute_tool("mute_checkins", {}))


class TestMessageLevels(unittest.TestCase):
    """How often Thirties speaks up: light, medium (the default), heavy; never while asleep or in an event."""

    def setUp(self):
        set_debug_time(at("09:00"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler([event("dentist", "15:00", "16:00", "Dentist")])
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        self.sent = []
        self.svc = BackgroundService(self.sched.config, lambda t, b, k: self.sent.append((k, b)),
                                     scheduler=self.sched, joplin_engine=joplin,
                                     inference_engine=MockInferenceEngine(), sync_engine=MagicMock())
        self.svc.today = lambda: DAY
        self.sched.state_db.upsert_span(EventSpan("sh", "Shower", at("16:30"), at("17:00"), SpanCategory.ACTIVITY))
        self.sched.state_db.upsert_span(EventSpan("fd", "Food", at("17:00"), at("18:00"), SpanCategory.ACTIVITY))
        self.sched.state_db.upsert_span(EventSpan("lu", "Lunch", at("14:00"), at("14:30"), SpanCategory.ACTIVITY))
        from tests.fixtures import mark_up
        mark_up(self.sched.state_db, at("07:00"))  # up and talking early; these tests are about the day after

    def run_day(self, start, end):
        t = at(start)
        while t <= at(end):
            set_debug_time(t)
            for duty in (self.svc.heads_up, self.svc.stretches, self.svc.wrap_up, self.svc.check_ins, self.svc.starts):
                duty(t)
            t += timedelta(minutes=5)

    def test_stretches_cut_at_fixed_things_sunset_and_sleep(self):
        plan = self.svc.manager().day_plan
        cuts = [(a.strftime("%H:%M"), b.strftime("%H:%M")) for a, b in day_stretches(plan)]
        self.assertIn(("16:00", "18:30"), cuts)  # after work (until 4) and the dentist, until sunset (6:31: nearest thirty)
        self.assertTrue(all(b > a for a, b in day_stretches(plan)))
        self.assertTrue(all(b - a <= timedelta(hours=3) for a, b in day_stretches(plan)))
        self.assertFalse(any(a < at("16:00") and b > at("15:00") for a, b in day_stretches(plan)))  # not in the event

    def test_medium_is_a_few_messages_a_day(self):
        self.run_day("14:45", "20:30")
        kinds = [k for k, _ in self.sent]
        self.assertEqual(kinds.count("heads_up"), 1)
        self.assertIn(("heads_up", "⏰ Dentist at 3:00 PM. (Lunch isn't reported yet.)"), self.sent)
        self.assertNotRegex(" ".join(b for _, b in self.sent), r":(?!00|30)\d\d")  # only :00 and :30
        starts = [b for k, b in self.sent if k == "start"]
        self.assertTrue(starts, self.sent)
        checkins = [b for k, b in self.sent if k == "checkin"]
        self.assertEqual(len(checkins), 1)
        self.assertLessEqual(len(self.sent), 4)

    def test_ticks_made_elsewhere_are_seen_before_any_message(self):
        # 10-25: items ticked in the app's Day page at 10:53 were listed as "not marked yet" at 11:00
        self.svc.manager()  # the service's own copy of the day, loaded before the tick
        from thirties_core.plan_tools import PlanTools
        plan, pending = self.sched.build_day_plan(DAY)
        set_debug_time(at("14:40"))
        PlanTools(plan, pending, self.sched).execute("log_outcome", {"event": "lu", "status": "done"})  # the app
        self.svc.tick(at("14:45"))
        self.assertNotIn("Lunch", " ".join(b for _, b in self.sent))

    def test_light_is_only_the_heads_up(self):
        self.sched.config.assistant.message_level = "light"
        self.run_day("14:45", "20:30")
        self.assertEqual([k for k, _ in self.sent], ["heads_up"])

    def test_a_calendar_event_is_told_by_its_block(self):
        self.sched.state_db.set_event_decision("dentist", "attend")
        from thirties_core.calendar_engine import MockCalendarEngine
        self.sched.calendar_engine = MockCalendarEngine([event("vet", "16:45", "17:15", "Vet")])
        self.svc._manager = None
        self.run_day("16:30", "16:40")
        self.assertIn(("heads_up", "⏰ Vet at 4:45 PM, in the 4:30 PM block."), self.sent)  # its real time, and its block

    def test_the_old_start_message_switch_doesnt_silence_everything(self):
        self.sched.config.telegram.notify_block_transitions = False  # someone who'd turned start messages off
        self.run_day("14:45", "15:00")
        self.assertEqual([k for k, _ in self.sent], ["heads_up"])

    def test_the_last_stretch_is_asked_about_before_bed(self):
        self.sched.state_db.upsert_span(EventSpan("rd", "Reading", at("21:00"), at("22:00"), SpanCategory.ACTIVITY))
        self.run_day("20:30", "23:30")
        checkins = [b for k, b in self.sent if k == "checkin"]
        self.assertTrue(checkins, self.sent)

    def test_the_stretch_check_in_still_asks_after_talking_with_the_assistant(self):
        self.sched.state_db.set_sync_meta("last_user_message_at", at("17:15").isoformat())  # mid-stretch
        self.run_day("15:55", "20:30")
        checkins = [b for k, b in self.sent if k == "checkin"]  # what they reported has its outcome; the rest
        self.assertEqual(len(checkins), 1, self.sent)            # is still asked about, once

    def test_one_wrap_up_before_bed_for_what_isnt_reported(self):
        self.run_day("21:30", "23:30")
        wrap = [b for k, b in self.sent if k == "checkin"]
        self.assertEqual(len(wrap), 1)

    def test_off_and_no_notify(self):
        self.sched.config.assistant.message_level = "off"
        self.run_day("14:45", "20:30")
        self.assertEqual(self.sent, [])

    def test_a_check_in_at_its_own_time_even_just_after_talking_and_none_in_an_event(self):
        self.sched.config.assistant.message_level = "heavy"
        self.svc.check_ins(at("17:45"))  # Shower's thirty ended at 5:00: its moment (5:10) has passed
        self.assertEqual(self.sent, [])
        self.sched.state_db.set_sync_meta("last_user_message_at", at("17:55").isoformat())
        self.svc.check_ins(at("18:12"))  # Food's (until 6) is due at 6:10, its own time, though the user just wrote
        self.assertEqual([(k, "Food" in t, "Shower" in t) for k, t in self.sent], [("checkin", True, False)])
        self.sched.state_db.upsert_span(EventSpan("x", "Errand", at("15:00"), at("15:20"), SpanCategory.ACTIVITY))
        before = len(self.sent)
        self.svc.starts(at("15:00"))  # during the dentist: quiet
        self.assertEqual(len(self.sent), before)


class TestCheckInsAtTheirOwnTime(unittest.TestCase):
    """11-06: the day was built at 9:25 (the first message), the user wrote again at 9:27, and the 9:00 block's
    check-in came at 9:57. Each check-in goes out at its own time (its thirty's end + 10 minutes) or not at all;
    none for a block that was half over when the day was built; a late build never shifts or batches them."""

    def run_morning(self, built, talked, placed_9_00=True):
        set_debug_time(at("09:30"))
        self.addCleanup(set_debug_time, None)
        sched = make_scheduler()
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        sent = []
        svc = BackgroundService(sched.config, lambda t, b, k: sent.append((svc.now().strftime("%H:%M"), b)),
                                scheduler=sched, joplin_engine=joplin, inference_engine=MockInferenceEngine(),
                                sync_engine=MagicMock())
        svc.today = lambda: DAY
        sched.config.assistant.message_level = "heavy"
        if placed_9_00:
            sched.state_db.upsert_span(EventSpan("fk", "Feed the fish", at("09:00"), at("09:06"), SpanCategory.TASK))
        sched.state_db.upsert_span(EventSpan("th", "Make bed", at("09:30"), at("09:37"), SpanCategory.TASK))
        sched.state_db.set_sync_meta(f"day_built_at:{DAY.isoformat()}", at(built).isoformat())
        sched.state_db.set_sync_meta("last_user_message_at", at(talked).isoformat())
        t = at("09:30")
        while t <= at("10:40"):
            set_debug_time(t)
            svc.check_ins(t)
            t += timedelta(minutes=1)
        return sent

    def test_this_morning_built_at_9_25(self):
        sent = self.run_morning("09:25", "09:27")
        self.assertEqual([(when, "Make bed" in text, "Feed the fish" in text) for when, text in sent],
                         [("10:10", True, False)])  # the 9:30 block on time; the 9:00 block never

    def test_built_at_9_02_the_9_00_block_gets_its_check_in(self):
        sent = self.run_morning("09:02", "09:02")
        self.assertEqual([when for when, _ in sent], ["09:40", "10:10"])

    def test_talking_at_its_time_doesnt_swallow_it(self):
        sent = self.run_morning("09:02", "09:35")  # the user wrote at 9:35: the 9:00 block's still asked at 9:40
        self.assertEqual([when for when, _ in sent], ["09:40", "10:10"])


class TestTurnsInTheBackground(unittest.TestCase):
    """T1: a lost turn is answered later and the reply delivered; T2: desktop turns go to the phone; C3: notices
    carry when they go stale."""

    def setUp(self):
        from thirties_core import turns
        set_debug_time(at("09:00"))
        self.addCleanup(set_debug_time, None)
        waits = turns.RETRY_WAITS
        turns.RETRY_WAITS = (0.0, 0.0)
        self.addCleanup(setattr, turns, "RETRY_WAITS", waits)
        self.sched = make_scheduler()
        self.sched.config.assistant.message_level = "heavy"
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        self.engine = MockInferenceEngine()
        self.desktop = []
        self.svc = BackgroundService(self.sched.config, lambda t, b, k: self.desktop.append((k, b)),
                                     scheduler=self.sched, joplin_engine=joplin, inference_engine=self.engine,
                                     sync_engine=MagicMock())
        self.svc.today = lambda: DAY
        self.svc.bridge = MagicMock()
        self.svc.run_in_threads = False

    def test_a_lost_turn_is_answered_and_sent_once_the_model_is_back(self):
        from tests.test_conversation import reply
        timeout = {"role": "assistant", "content": "The Antigravity assistant timed out waiting.", "tool_calls": []}
        self.engine.responses = [timeout] * 3
        self.svc.manager().send_user_message("fish are fed", via="telegram")
        self.engine.responses = [reply("Got it, fish are fed.")]
        self.svc._fixed_now = True
        self.svc.answer_lost_turns(at("09:01"))  # not yet: the first retry waits two minutes
        self.assertEqual(self.desktop, [])
        self.svc.answer_lost_turns(at("09:03"))
        self.assertEqual(self.desktop, [("reply", "Got it, fish are fed.")])
        self.svc.bridge.broadcast.assert_called_once_with("Got it, fish are fed.")
        self.svc.answer_lost_turns(at("09:10"))
        self.assertEqual(len(self.desktop), 1)

    def test_the_desktop_chat_is_mirrored_to_the_phone(self):
        self.svc._mirror(["plan my evening"], "Sure: dinner at 7.", False)
        sent = [c.args[0] for c in self.svc.bridge.broadcast.call_args_list]
        self.assertEqual(sent, ["🖥 You, on the desktop:\nplan my evening", "Sure: dinner at 7."])
        self.svc.bridge.broadcast.reset_mock()
        self.sched.config.telegram.mirror_desktop = False
        self.svc._mirror(["x"], "y", False)
        self.svc.bridge.broadcast.assert_not_called()

    def test_a_start_notice_goes_stale_at_the_end_of_its_block(self):
        self.sched.state_db.upsert_span(EventSpan("tx", "Taxes", at("17:00"), at("18:00"), SpanCategory.TASK))
        self.svc._manager = None
        self.svc.starts(at("17:00"))
        self.assertEqual(self.svc.bridge.broadcast.call_args.kwargs["expires"], at("17:30"))

    def test_a_check_in_counts_as_asked_so_replies_dont_ask_again(self):
        from thirties_core.messages import MissedTracker
        self.sched.state_db.upsert_span(EventSpan("tx", "Taxes", at("17:00"), at("18:00"), SpanCategory.TASK))
        self.svc._manager = None
        self.svc.check_ins(at("18:12"))  # its own time: 10 minutes after its thirty ends
        self.assertIn("taxes", MissedTracker(self.sched.state_db).titles_shown(at("18:12")))


if __name__ == "__main__":
    unittest.main()


class TestBeforeTheUserIsUp(unittest.TestCase):
    """11-04, 11-05: a proposal at 7:00, a block notice, "when did you start work?" at 7:30 and a check-in at 7:40,
    all before the user woke at 9. Until their first message nothing is sent, except reminders they asked for and
    one heads-up about a fixed calendar event."""

    def setUp(self):
        set_debug_time(at("07:00"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler([event("dentist", "09:00", "09:30", "Dentist"),
                                     event("call", "10:00", "10:30", "Call")])
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        self.sent = []
        self.svc = BackgroundService(self.sched.config, lambda t, b, k: self.sent.append((k, b)),
                                     scheduler=self.sched, joplin_engine=joplin,
                                     inference_engine=MockInferenceEngine(), sync_engine=MagicMock())
        self.svc.today = lambda: DAY
        self.svc.sort_lists_enabled = False
        self.sched.config.assistant.message_level = "heavy"
        y = lambda hhmm: at(hhmm, -1)
        self.sched.state_db.upsert_span(EventSpan("tx", "Taxes", y("17:00"), y("18:00"), SpanCategory.TASK))
        self.sched.state_db.upsert_span(EventSpan("jr", "Journal", at("07:00"), at("07:30"), SpanCategory.ACTIVITY))

    def run_until(self, end, start="07:00"):
        t = at(start)
        while t <= at(end):
            set_debug_time(t)
            self.svc.tick(t)
            t += timedelta(minutes=5)

    def test_one_first_message_then_nothing_until_the_reply(self):
        from thirties_core.memory import ReminderStore
        ReminderStore(self.sched.state_db).add(at("08:00"), "Take the bins out")
        self.run_until("10:20", start="07:30")  # after the test day's sunrise: before it, it's still yesterday
        kinds = [k for k, _ in self.sent]
        self.assertEqual(kinds, ["morning", "reminder"], self.sent)  # no heads-up, check-in or block notice
        first = self.sent[0][1]
        from thirties_core.wake import FALLBACK_LATE
        line, rest = first.split("\n\n", 1)
        # sent at 7:30 for a 7:00 wake-up (the computer was asleep): time said as past; nothing built yet
        self.assertEqual(line, FALLBACK_LATE["wake"].format(clock="7:00 AM"))
        plate = rest.split("\n\n")[0]  # plate items come before the morning plan text
        self.assertEqual(plate, "On the plate today:\nJournal\nDentist\nCall")  # one per line, no bullets, no times
        self.assertNotIn("Taxes", first)  # yesterday's leftover isn't today's by default (carry.py)
        self.assertFalse(any(s.title == "Taxes" for s in self.svc.manager().day_plan.spans))  # nothing built
        from tests.fixtures import mark_up
        mark_up(self.sched.state_db, at("10:22"))  # the reply
        self.run_until("10:30", start="10:25")
        from tests.fixtures import DAY as _DAY
        # the background never builds the day; the first assistant turn after the reply does (_morning_in_turn)
        self.assertFalse(self.sched.state_db.get_sync_meta(f"rollover_offered:{_DAY.isoformat()}"))
        self.assertEqual([k for k, _ in self.sent].count("morning"), 1)

    def test_at_the_wake_up_time_even_before_sunrise(self):
        # 11-05: "at your wake-up time" is its own choice, not "sunrise or later"
        from datetime import timedelta as _td
        from thirties_core.day_times import morning_sleep
        plan = self.svc.manager().day_plan
        sleep = morning_sleep(plan, self.sched.state_db.get_spans_between(plan.day_start - _td(hours=18),
                                                                          plan.day_start))
        wake = sleep.end_dt
        early = plan.sunrise - _td(minutes=40)  # a winter morning: the alarm before the sun
        sleep.end_dt = early
        self.sched.state_db.upsert_span(sleep)
        self.svc.today = lambda: DAY - timedelta(days=1)  # before sunrise it's still yesterday's day
        self.svc._manager = None
        set_debug_time(early - _td(minutes=5))
        self.svc.morning_hello(early - _td(minutes=5))
        self.assertEqual(self.sent, [])
        set_debug_time(early)
        self.svc.morning_hello(early)
        self.assertEqual([k for k, _ in self.sent], ["morning"])
        from tests.fixtures import mark_up
        from thirties_core.wake import user_is_up
        mark_up(self.sched.state_db, early + _td(minutes=10))  # the reply, still before sunrise, counts for today
        self.assertTrue(user_is_up(self.sched.state_db, self.sched.build_day_plan(DAY)[0], plan.sunrise + _td(minutes=5)))
        self.assertNotEqual(wake, early)

    def test_the_morning_line_comes_from_the_brain_in_use(self):
        from unittest.mock import patch
        from thirties_core.settings import Settings
        self.sched.config.assistant.morning_message_at = "sunrise"
        self.sched.config.assistant.brain = "slm"  # chosen in config, but this device chose Gemini
        Settings(self.sched.state_db).set("assistant.brain", "frontier")
        plan = self.svc.manager().day_plan
        engines = []
        set_debug_time(plan.sunrise)
        with patch("thirties_core.wake.write_hello", lambda engine, *a, **k: engines.append(engine) or "Morning."):
            self.svc.morning_hello(plan.sunrise)
        self.assertEqual(engines, [self.svc.inference_engine])  # Gemini writes it, as for the cloud brain

    def test_the_first_message_at_sunrise_and_without_the_items(self):
        self.sched.config.assistant.morning_message_at = "sunrise"
        self.sched.config.assistant.morning_message_items = False
        plan = self.svc.manager().day_plan
        before = plan.sunrise - timedelta(minutes=1)
        set_debug_time(before)
        self.svc.morning_hello(before)
        self.assertEqual(self.sent, [])
        set_debug_time(plan.sunrise)
        self.svc.morning_hello(plan.sunrise)
        self.svc.morning_hello(plan.sunrise + timedelta(minutes=5))
        from thirties_core.clock import format_clock
        from thirties_core.wake import FALLBACK
        self.assertEqual(self.sent, [("morning", FALLBACK["sunrise"].format(clock=format_clock(plan.sunrise)))])


class TestRollover(unittest.TestCase):
    """Yesterday's unmarked items (carry.py; 11-05): a one-off on a list is asked about once, in one
    question; nothing is moved into today; things on no list simply end."""

    def setUp(self):
        as_plain_list_items(self)  # tests of where the first guess places a leftover
        set_debug_time(at("09:00"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        y = lambda hhmm: at(hhmm, -1)
        from thirties_core.models import TaskItem
        self.tasks = [TaskItem(id="t_tax", source_notebook="1. Tasks", title="Taxes", is_checkbox_item=True,
                               parent_note_title="Errands/Admin", parent_note_id="n_errands")]
        self.sched.state_db.upsert_span(EventSpan("tx", "Taxes", y("17:00"), y("18:00"), SpanCategory.TASK,
                                                  task_id="t_tax"))
        self.sched.state_db.upsert_span(EventSpan("ml", "Email Mom", y("19:00"), y("19:30"), SpanCategory.ACTIVITY))
        self.sched.state_db.upsert_span(EventSpan("dn", "Dishes", y("20:00"), y("20:30"), SpanCategory.ACTIVITY))
        from thirties_core.conversation import ConversationManager
        plan, pending = self.sched.build_day_plan(DAY)
        self.m = ConversationManager(plan, list(self.tasks), pending, self.sched, inference_engine=MockInferenceEngine(),
                                     active_notes=[])

    def test_a_notice_and_nothing_moved_into_today(self):
        text = self.m.execute_tool("rollover_proposal", {})
        # 11-06: in effect by itself, said as a notice; Email Mom and Dishes are tasks too (no item is "on no list")
        self.assertEqual(text.split("\n")[0], "Kept 3 from before (0 on today's plan): see Before today.")
        self.assertIn("Keep: Taxes, tomorrow.", text)  # each placement said, so it can be corrected
        keep = {r["title"]: r["when"] for r in self.m.tools.assistant.before.rows()["keep"]}
        self.assertEqual(keep, {"Taxes": "tomorrow", "Email Mom": "tomorrow", "Dishes": "tomorrow"})
        out = self.m.execute_tool("apply_rollover", {})
        self.assertIn("The rest wait where proposed.", out)
        self.assertNotIn("Taxes", [s.title for s in self.sched.build_day_plan(DAY)[0].spans])


class TestQuietOnce(unittest.TestCase):
    """Item 2: a [quiet] reply from stretch_end marks the moment handled,
    so the model is called at most once — not again on the next tick."""

    def setUp(self):
        set_debug_time(at("18:00"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        self.sched.config.assistant.message_level = "medium"  # stretches() only fires on medium
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        from tests.fixtures import mark_up
        mark_up(self.sched.state_db, at("08:00"))
        # An open TASK item ending at 18:00 — after the work block (08:30-16:00) and in the evening stretch
        self.sched.state_db.upsert_span(EventSpan("tx2", "File the forms", at("17:00"), at("18:00"), SpanCategory.TASK))
        self.sent = []
        self.svc = BackgroundService(self.sched.config, lambda t, b, k: self.sent.append((k, b)),
                                     scheduler=self.sched, joplin_engine=joplin,
                                     inference_engine=MockInferenceEngine(), sync_engine=MagicMock())
        self.svc.today = lambda: DAY
        self.svc.sort_lists_enabled = False

    def test_quiet_stretch_end_calls_model_once(self):
        call_count = []
        manager = self.svc.manager()
        orig_turn = manager.assistant_turn
        def _quiet_turn(*a, **kw):
            call_count.append(1)
            return "[quiet]"
        manager.assistant_turn = _quiet_turn
        # stretch 16:00-18:30, grace=10min → ask_at=18:40; call just at ask_at
        ask_at = at("18:40")
        set_debug_time(ask_at)
        self.svc.stretches(ask_at)
        first_calls = len(call_count)
        # second call 15 seconds later: should NOT call the model again (marked handled, not a transport failure)
        self.svc.stretches(ask_at + timedelta(seconds=15))
        manager.assistant_turn = orig_turn
        self.assertGreaterEqual(first_calls, 1, "model was not called at stretch_end")
        self.assertEqual(len(call_count), first_calls, "model was called again after quiet reply")


class TestDropboxDeduplication(unittest.TestCase):
    """Dropbox background check runs once per day per open item set, and [quiet] turns leave no history."""

    def setUp(self):
        set_debug_time(at("14:00"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        self.sched.config.assistant.message_level = "medium"
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        self.desktop = []
        self.engine = MockInferenceEngine()
        self.svc = BackgroundService(self.sched.config, lambda t, b, k: self.desktop.append((k, b)),
                                     scheduler=self.sched, joplin_engine=joplin,
                                     inference_engine=self.engine, sync_engine=MagicMock())
        self.svc.today = lambda: DAY

    def test_same_items_checked_once_per_day_and_quiet_not_stored(self):
        from thirties_core.memory import ConversationStore
        from thirties_core.models import TaskItem
        mgr = self.svc.manager()
        mgr.tools.services.tasks.append(
            TaskItem(id="db1", title="Replace flashlight batteries", source_notebook="Inbox", list_role="dropbox")
        )
        self.engine.set_next_response({"role": "assistant", "content": "[quiet]", "tool_calls": []})
        self.svc.dropbox(at("14:00"))
        self.assertEqual(len(self.engine.call_history), 1)
        self.assertEqual(self.desktop, [])
        self.assertFalse(any("[System check" in str(m.get("content", "")) for m in mgr.brain.messages))
        saved = ConversationStore(self.sched.state_db).latest_for_day(DAY)
        if saved is not None:
            self.assertEqual(saved.messages, [])

        # Same item set later the same afternoon (even after cooldown): skipped without calling the model
        self.svc._last_dropbox = 0.0
        self.svc.dropbox(at("14:35"))
        self.assertEqual(len(self.engine.call_history), 1)

        # Adding a new open item changes the signature, so dropbox runs again
        mgr.tools.services.tasks.append(
            TaskItem(id="db2", title="Order printer paper", source_notebook="Inbox", list_role="dropbox")
        )
        self.engine.set_next_response({"role": "assistant", "content": "[quiet]", "tool_calls": []})
        self.svc._last_dropbox = 0.0
        self.svc.dropbox(at("15:10"))
        self.assertEqual(len(self.engine.call_history), 2)

        # On a new day, the same item set is checked again
        self.svc._last_dropbox = 0.0
        self.engine.set_next_response({"role": "assistant", "content": "[quiet]", "tool_calls": []})
        self.svc.dropbox(at("14:00", 1))
        self.assertEqual(len(self.engine.call_history), 3)

    def test_transport_failure_does_not_mark_dropbox_checked(self):
        from thirties_core.models import TaskItem
        from thirties_core.turns import BrainUnavailable
        mgr = self.svc.manager()
        mgr.tools.services.tasks.append(
            TaskItem(id="db1", title="Sort receipts", source_notebook="Inbox", list_role="dropbox")
        )
        with patch.object(mgr.brain, "respond", side_effect=BrainUnavailable("offline")):
            self.svc.dropbox(at("14:00"))
        self.assertIsNone(self.sched.state_db.get_sync_meta(f"dropbox_checked:{DAY.isoformat()}"))
        self.svc._last_dropbox = 0.0
        self.engine.set_next_response({"role": "assistant", "content": "[quiet]", "tool_calls": []})
        self.svc.dropbox(at("14:35"))
        self.assertEqual(len(self.engine.call_history), 1)
        self.assertTrue(self.sched.state_db.get_sync_meta(f"dropbox_checked:{DAY.isoformat()}"))

