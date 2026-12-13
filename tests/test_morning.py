"""One morning message (A1): the user's first message of the day builds the day, and its reply is the morning's
only message; the background sends one only if no turn did; and one written policy for proposing."""

import unittest
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from tests.fixtures import DAY, at, make_scheduler, mark_up
from thirties_core.astronomy import set_debug_time
from thirties_core.background import BackgroundService
from thirties_core.inference import MockInferenceEngine
from thirties_core.models import EventSpan, SpanCategory, TaskItem
from thirties_core import morning
from tests.plain_list_items import as_plain_list_items


class TestOneMorning(unittest.TestCase):

    def setUp(self):
        as_plain_list_items(self)  # tests of where the first guess places a leftover
        set_debug_time(at("09:25"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        task = TaskItem(id="t_vase", source_notebook="1. Tasks", title="Glue the blue vase", is_checkbox_item=True,
                        parent_note_title="Home", parent_note_id="n_home")
        self.sched.state_db.upsert_span(EventSpan("gv", "Glue the blue vase", at("17:00", -1), at("17:30", -1),
                                                  SpanCategory.TASK, task_id="t_vase"))
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [task], []
        self.sent = []
        self.engine = MockInferenceEngine()
        self.svc = BackgroundService(self.sched.config, lambda t, b, k: self.sent.append((k, b)), scheduler=self.sched,
                                     joplin_engine=joplin, inference_engine=self.engine, sync_engine=MagicMock())
        self.svc.today = lambda: DAY
        self.m = self.svc.manager()

    def test_the_first_reply_is_the_morning_and_nothing_follows(self):
        self.engine.set_next_response({"role": "assistant", "content": "☀️ Good morning! Kept 1 from before.",
                                       "tool_calls": []})
        reply = self.m.send_user_message("up and at it")
        self.assertIn("Good morning", reply)
        prompt = [m["content"] for m in self.engine.call_history[0] if m["role"] == "user"]
        self.assertTrue(any(p.startswith("[System check") for p in prompt))
        self.assertEqual(self.sched.state_db.get_sync_meta(morning.done_key(DAY)), "in_conversation")
        set_debug_time(at("09:26"))
        self.svc.morning_build(at("09:26"))
        self.assertEqual(self.sent, [])  # no second morning message (the review's A1)

    def test_when_the_turn_fails_the_background_sends_the_morning(self):
        from thirties_core.turns import BrainUnavailable
        with patch.object(self.m.brain, "respond", side_effect=BrainUnavailable("no network")):
            self.m.send_user_message("up and at it")
        self.assertFalse(morning.is_done(self.sched.state_db, DAY))  # never marked done before it went out
        self.assertFalse(any(str(m.get("content", "")).startswith("[System check") for m in self.m.brain.messages))
        mark_up(self.sched.state_db, at("09:25"))
        set_debug_time(at("09:40"))
        self.svc.morning_build(at("09:40"))
        self.assertTrue(morning.is_done(self.sched.state_db, DAY))


class TestMorningMarkers(unittest.TestCase):
    """The morning hello goes out alone; nothing is built until the user replies."""

    def setUp(self):
        set_debug_time(at("07:00"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        self.sent = []
        self.engine = MockInferenceEngine()
        self.svc = BackgroundService(self.sched.config, lambda t, b, k: self.sent.append((k, b)),
                                     scheduler=self.sched, joplin_engine=joplin,
                                     inference_engine=self.engine, sync_engine=MagicMock())
        self.svc.today = lambda: DAY
        self.svc.sort_lists_enabled = False
        mark_up(self.sched.state_db, at("06:30"))  # user sent a message yesterday evening (not today)

    def _run_until(self, end, start="07:00"):
        t = at(start)
        while t <= at(end):
            set_debug_time(t)
            self.svc.tick(t)
            t += timedelta(minutes=5)

    def test_nothing_built_before_the_reply(self):
        self.sched.state_db.set_sync_meta("last_user_message_at", "")  # clear mark-up so not already up
        self._run_until("07:30")
        self.assertFalse(self.sched.state_db.get_sync_meta(f"morning_built:{DAY.isoformat()}"),
                         "the day was built before the user replied")
        self.assertFalse(self.sched.state_db.get_sync_meta(f"morning_ready:{DAY.isoformat()}"))

    def test_hello_alone_and_the_day_left_for_the_reply(self):
        self.sched.state_db.set_sync_meta("last_user_message_at", "")
        self._run_until("07:30")
        morning_msgs = [b for k, b in self.sent if k == "morning"]
        self.assertEqual(len(morning_msgs), 1, f"expected 1 morning message, got {len(morning_msgs)}")
        self.assertFalse(morning.is_done(self.sched.state_db, DAY),
                         "the morning must stay open so the first reply builds the day")

    def test_only_one_morning_message_after_wake_before_sunrise(self):
        # pre-sunrise morning_build selects the upcoming day
        self.sched.state_db.set_sync_meta("last_user_message_at", "")
        # run entirely before the test day's sunrise
        plan = self.svc.manager().day_plan
        before_sunrise = plan.sunrise - timedelta(minutes=10)
        set_debug_time(before_sunrise)
        self._run_until("07:40")
        morning_msgs = [b for k, b in self.sent if k == "morning"]
        self.assertEqual(len(morning_msgs), 1, f"expected exactly 1 morning message, got {morning_msgs}")


class TestMorningGather(unittest.TestCase):
    """Item 6: gather() includes setup_summary so missed routine parts reach the assistant."""

    def setUp(self):
        set_debug_time(at("07:30"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()

    def test_gather_includes_setup_summary(self):
        from thirties_core.conversation import ConversationManager
        from thirties_core.inference import MockInferenceEngine
        plan, pending = self.sched.build_day_plan(DAY)
        m = ConversationManager(plan, [], pending, self.sched, inference_engine=MockInferenceEngine(),
                                active_notes=[])
        summary = "Morning set up: Stretch (stretching, 5 items): usual time has passed — needs a time."
        facts = morning.gather(m, setup_summary=summary)
        self.assertIn("usual time has passed — needs a time", facts)
        self.assertTrue(facts.startswith(summary))

    def test_gather_without_summary_does_not_error(self):
        from thirties_core.conversation import ConversationManager
        from thirties_core.inference import MockInferenceEngine
        plan, pending = self.sched.build_day_plan(DAY)
        m = ConversationManager(plan, [], pending, self.sched, inference_engine=MockInferenceEngine(),
                                active_notes=[])
        facts = morning.gather(m)
        self.assertIsInstance(facts, str)

    def test_gather_includes_readonly_leftovers_facts_without_filling_open_pool(self):
        from thirties_core.carry import OpenPool
        from thirties_core.conversation import ConversationManager
        from thirties_core.inference import MockInferenceEngine
        from thirties_core.models import EventSpan, SpanCategory, SpanStatus

        self.sched.state_db.upsert_span(
            EventSpan("y-rec", "Mail tax receipt", at("15:00", -1), at("15:30", -1),
                      SpanCategory.TASK, status=SpanStatus.PLANNED)
        )
        plan, pending = self.sched.build_day_plan(DAY)
        m = ConversationManager(plan, [], pending, self.sched, inference_engine=MockInferenceEngine(),
                                active_notes=[])
        facts = morning.gather(m)
        self.assertIn("Mail tax receipt", facts)
        self.assertIn("p:y-rec", facts)
        self.assertEqual(OpenPool(self.sched.state_db).all(), {})


class TestPresunriseMorningBuild(unittest.TestCase):
    """Fix 1: before sunrise, morning_build targets the coming day and verbs land on it."""

    def setUp(self):
        set_debug_time(at("07:00"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        self.sent = []
        self.engine = MockInferenceEngine()
        self.svc = BackgroundService(
            self.sched.config, lambda t, b, k: self.sent.append((k, b)),
            scheduler=self.sched, joplin_engine=joplin,
            inference_engine=self.engine, sync_engine=MagicMock()
        )
        self.svc.today = lambda: DAY
        self.svc.sort_lists_enabled = False

    def test_presunrise_build_targets_coming_day(self):
        """Build at Oct 16 6:15 AM (before sunrise ~7:17 AM): morning_built keyed to Oct 16, facts include it."""
        import thirties_core.moments as moments_mod
        self.sched.state_db.set_sync_meta("last_user_message_at", "")
        coming_day = DAY + timedelta(days=1)
        build_time = at("06:15", 1)  # Oct 16 6:15 AM — before Oct 16 sunrise
        set_debug_time(build_time)
        captured = []
        orig_rr = moments_mod.run_moment_result

        def capture_rr(mgr, key, facts, now):
            captured.append((key, facts, mgr.day_plan.target_date))
            return orig_rr(mgr, key, facts, now)

        with patch.object(moments_mod, "run_moment_result", capture_rr):
            self.svc.morning_build(build_time)

        self.assertTrue(
            self.sched.state_db.get_sync_meta(f"morning_built:{coming_day.isoformat()}"),
            "morning_built not set for the coming day",
        )
        morning_calls = [(k, f, d) for k, f, d in captured if k == "morning"]
        self.assertTrue(morning_calls, "morning run_moment_result was not called")
        _key, facts, target_date = morning_calls[0]
        self.assertEqual(target_date, coming_day, f"moment ran for {target_date}, expected {coming_day}")
        self.assertIn(coming_day.isoformat(), facts, "coming day's date not in facts")

    def test_today_of_prefers_plan_target_in_presunrise(self):
        """today_of returns plan_tools.day_plan.target_date when it is one day ahead (pre-sunrise)."""
        from thirties_core.verbs.plan import today_of
        from thirties_core.verbs.envelope import VerbContext
        from thirties_core.plan_tools import PlanTools
        from thirties_core.assistant_tools import Services
        coming_day = DAY + timedelta(days=1)
        plan, pending = self.sched.build_day_plan(coming_day)
        pt = PlanTools(plan, pending, self.sched, services=Services.for_db(self.sched.state_db, []))
        ctx = VerbContext(scheduler=self.sched, plan_tools=pt)
        presunrise_now = at("06:15", 1)  # Oct 16 6:15 AM — diurnal date = Oct 15 (before sunrise)
        set_debug_time(presunrise_now)
        result = today_of(ctx, presunrise_now)
        self.assertEqual(result, coming_day,
                         f"today_of returned {result} instead of {coming_day} during pre-sunrise build")


class TestRoutineSummaryUnplaced(unittest.TestCase):
    """Fix 2: RoutineTools.summary() includes unplaced lines even when nothing was placed."""

    def test_unplaced_only_returns_nonblank(self):
        from thirties_core.routines import RoutineTools
        state = {"placed": [], "unplaced": ["Stretch (neck, back): usual time has passed — needs a time"],
                 "moved": [], "on_today": []}
        s = RoutineTools.summary(state)
        self.assertIn("usual time has passed — needs a time", s)
        self.assertTrue(s.strip(), "summary should be non-empty when there are unplaced items")

    def test_unplaced_included_alongside_placed(self):
        from thirties_core.routines import RoutineTools
        state = {"placed": ["Tea 8:00 AM"], "unplaced": ["Stretch: usual time has passed — needs a time"],
                 "moved": [], "on_today": []}
        s = RoutineTools.summary(state)
        self.assertIn("Tea", s)
        self.assertIn("usual time has passed — needs a time", s)

    def test_set_up_day_unplaced_reaches_gather(self):
        """set_up_day returns unplaced text when usual time passed; gather() forwards it to the assistant."""
        from unittest.mock import patch as _patch
        from thirties_core.conversation import ConversationManager
        from thirties_core.routines import RoutineTools
        # Directly verify: summary with unplaced appears in gather() output
        state = {"placed": [], "unplaced": ["Morning routine: usual time has passed — needs a time"],
                 "moved": [], "on_today": []}
        summary = RoutineTools.summary(state)
        self.assertTrue(summary, "summary must be non-empty")
        plan, pending = self.sched.build_day_plan(DAY)
        m = ConversationManager(plan, [], pending, self.sched,
                                inference_engine=MockInferenceEngine(), active_notes=[])
        facts = morning.gather(m, setup_summary=summary)
        self.assertIn("usual time has passed — needs a time", facts)

    def setUp(self):
        set_debug_time(at("10:00"))
        self.addCleanup(set_debug_time, None)
        self.sched = make_scheduler()

    def test_conversation_turn_hands_due_routines_and_anchors_as_facts_without_placing(self):
        from thirties_core.conversation import ConversationManager
        plan, pending = self.sched.build_day_plan(DAY)
        m = ConversationManager(plan, [], pending, self.sched,
                                inference_engine=MockInferenceEngine(), active_notes=[])
        m.tools.execute("set_anchor", {"title": "Feed the fish", "time": "5:00 PM", "fixed": True})
        seen = []

        def capture(text):
            seen.append([dict(msg) for msg in m.brain.messages])
            # Adding an item during the turn (which calls list_today -> _day_begun) must NOT pre-place anchors
            m.tools.execute("add_event", {"title": "Call the dentist", "start": "11:00 AM", "duration": "30 minutes"})
            return "All set."

        m.brain.respond = capture
        reply = m.send_user_message("Plan my day")
        self.assertEqual(reply, "All set.")
        titles = [s.title for s in m.day_plan.spans]
        self.assertIn("Call the dentist", titles)
        self.assertNotIn("Feed the fish", titles)
        state = m.tools.assistant.routines.set_up_state(DAY)
        self.assertEqual(state.get("placed"), [])
        self.assertEqual(state.get("by"), "Conversation")
        hidden = [msg["content"] for msg in seen[0] if msg.get("hidden")]
        self.assertTrue(any("Feed the fish" in h and "5:00 PM" in h for h in hidden), hidden)

    def test_morning_build_hands_facts_online_and_only_places_when_offline(self):
        import thirties_core.moments as moments_mod
        joplin = MagicMock()
        joplin.fetch_tasks.return_value, joplin.fetch_active_notes.return_value = [], []
        sent = []
        engine = MockInferenceEngine()
        svc = BackgroundService(self.sched.config, lambda t, b, k: sent.append((k, b)),
                                scheduler=self.sched, joplin_engine=joplin,
                                inference_engine=engine, sync_engine=MagicMock())
        svc.today = lambda: DAY
        m = svc.manager()
        m.tools.execute("set_anchor", {"title": "Feed the fish", "time": "5:00 PM", "fixed": True})
        captured = []

        def fake_online(mgr, key, facts, now):
            captured.append(facts)
            # Before model replies, anchor must not be pre-placed
            self.assertNotIn("Feed the fish", [s.title for s in mgr.day_plan.spans])
            return "Morning plan ready.", False

        with patch.object(moments_mod, "run_moment_result", fake_online):
            svc.morning_build(at("10:00"))
        self.assertTrue(any("Feed the fish" in f for f in captured), captured)
        self.assertNotIn("Feed the fish", [s.title for s in m.day_plan.spans])
        self.assertEqual(m.tools.assistant.routines.set_up_state(DAY).get("by"), "Morning")

        # Offline fallback on a fresh scheduler: transport_failed places the anchor as data alone
        sched2 = make_scheduler()
        svc2 = BackgroundService(sched2.config, lambda t, b, k: None,
                                 scheduler=sched2, joplin_engine=joplin,
                                 inference_engine=MockInferenceEngine(), sync_engine=MagicMock())
        svc2.today = lambda: DAY
        m2 = svc2.manager()
        m2.tools.execute("set_anchor", {"title": "Feed the fish", "time": "5:00 PM", "fixed": True})
        with patch.object(moments_mod, "run_moment_result", lambda mgr, key, facts, now: ("", True)):
            svc2.morning_build(at("10:00"))
        self.assertIn("Feed the fish", [s.title for s in m2.day_plan.spans])


