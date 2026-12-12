import json
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from thirties_core.config import TelegramConfig, ThirtiesConfig
from thirties_core.inference import MockInferenceEngine
from thirties_core.models import EventSpan, SpanCategory
from thirties_core.scheduler import DeterministicScheduler, StateDatabase
from thirties_core.telegram_bridge import TelegramClient, ThirtiesTelegramBridge


class TestTelegramClient(unittest.TestCase):
    def setUp(self):
        self.client = TelegramClient("123456:FAKE_TOKEN")

    def test_chunk_text_short(self):
        text = "Hello world"
        chunks = self.client._chunk_text(text, max_len=100)
        self.assertEqual(chunks, ["Hello world"])

    def test_chunk_text_long(self):
        lines = [f"Line {i}" for i in range(200)]
        text = "\n".join(lines)
        chunks = self.client._chunk_text(text, max_len=100)
        self.assertTrue(len(chunks) > 1)
        rejoined = "".join(chunks)
        self.assertEqual(rejoined, text)

    @patch("urllib.request.urlopen")
    def test_get_me_success(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "ok": True,
            "result": {"id": 999, "username": "thirties_test_bot", "first_name": "Thirties Bot"}
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        me = self.client.get_me()
        self.assertEqual(me["username"], "thirties_test_bot")

    @patch("urllib.request.urlopen")
    def test_send_message_markdown_success(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"ok": True, "result": {}}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        ok = self.client.send_message(12345, "*Bold Text*")
        self.assertTrue(ok)
        self.assertEqual(mock_urlopen.call_count, 1)

    @patch("urllib.request.urlopen")
    def test_send_message_fallback_on_markdown_error(self, mock_urlopen):
        err_response = urllib.error.HTTPError(
            url="https://api.telegram.org",
            code=400,
            msg="Bad Request: can't parse entities",
            hdrs={},
            fp=None,
        )
        success_resp = MagicMock()
        success_resp.read.return_value = json.dumps({"ok": True, "result": {}}).encode("utf-8")
        
        mock_urlopen.side_effect = [err_response, MagicMock(__enter__=MagicMock(return_value=success_resp))]

        ok = self.client.send_message(12345, "Unbalanced _markdown", parse_mode="Markdown")
        self.assertTrue(ok)
        self.assertEqual(mock_urlopen.call_count, 2)

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_a_dropped_send_is_retried_then_kept_for_later(self, mock_urlopen, _sleep):
        ok_resp = MagicMock()
        ok_resp.read.return_value = json.dumps({"ok": True, "result": {}}).encode("utf-8")
        sent = MagicMock(__enter__=MagicMock(return_value=ok_resp))
        dropped = urllib.error.URLError(ConnectionResetError())  # broke while going out: never reached Telegram
        mock_urlopen.side_effect = [dropped, sent]
        self.assertTrue(self.client.send_message(12345, "Lunch"))  # a second try gets through
        mock_urlopen.side_effect = [dropped] * 3
        self.assertFalse(self.client.send_message(12345, "We could start winding the clock"))
        self.assertEqual(len(self.client.undelivered), 1)
        mock_urlopen.side_effect = [sent]
        self.client.flush_undelivered()
        self.assertEqual(self.client.undelivered, [])
        body = json.loads(mock_urlopen.call_args[0][0].data)
        self.assertTrue(body["text"].startswith("(Sent late") and body["text"].endswith("winding the clock"))


def _ok():
    resp = MagicMock()
    resp.read.return_value = json.dumps({"ok": True, "result": {"message_id": 7}}).encode("utf-8")
    return MagicMock(__enter__=MagicMock(return_value=resp))


def _too_many(seconds):
    import io
    answer = {"parameters": {"retry_after": float(seconds)}}  # what Telegram sends back with a 429
    return urllib.error.HTTPError(url="", code=429, msg="Too Many Requests", hdrs={},
                                  fp=io.BytesIO(json.dumps(answer).encode("utf-8")))


class TestSendingOnce(unittest.TestCase):
    """A message is sent again only when it provably never reached Telegram: one sent message is one message on
    the phone, never dozens."""

    def setUp(self):
        self.client = TelegramClient("1:X")
        self.saved = []
        self.client.on_undelivered = self.saved.append

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_a_read_timeout_counts_as_sent_and_is_never_sent_again(self, mock_urlopen, _sleep):
        mock_urlopen.side_effect = [TimeoutError("The read operation timed out"), _ok(), _ok()]
        self.assertTrue(self.client.send_message(5, "Your evening, from 6:00"))
        self.assertEqual(mock_urlopen.call_count, 1)  # one send, no retries
        self.assertEqual((self.client.undelivered, self.saved), ([], []))  # and nothing queued to send again
        self.client.flush_undelivered()
        self.assertEqual(mock_urlopen.call_count, 1)

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_a_connect_error_is_tried_again(self, mock_urlopen, sleep):
        mock_urlopen.side_effect = [urllib.error.URLError(ConnectionRefusedError()), _ok()]
        self.assertTrue(self.client.send_message(5, "Lunch is on at 12:30"))
        self.assertEqual(mock_urlopen.call_count, 2)
        sleep.assert_called_once_with(TelegramClient.RETRY_WAITS[0])

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_too_many_requests_is_waited_out_once(self, mock_urlopen, sleep):
        mock_urlopen.side_effect = [_too_many(3), _ok()]
        self.assertTrue(self.client.send_message(5, "Bins out at 9"))
        sleep.assert_called_once_with(3.0)
        self.assertEqual(mock_urlopen.call_count, 2)
        mock_urlopen.side_effect = [_too_many(3), _too_many(30)]
        self.assertFalse(self.client.send_message(5, "Kettle descaled?"))  # a second 429: kept, sends held
        self.assertEqual(mock_urlopen.call_count, 4)
        self.assertFalse(self.client.send_message(5, "One more thing"))  # held: not even tried
        self.assertEqual(mock_urlopen.call_count, 4)
        self.assertEqual([u[1] for u in self.client.undelivered], ["Kettle descaled?", "One more thing"])

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_the_queue_never_sends_what_just_went_out(self, mock_urlopen, _sleep):
        mock_urlopen.side_effect = [_ok()]
        self.client.send_message(5, "Water the ferns", parse_mode=None)
        self.client.undelivered.append((5, "Water the ferns", 0.0 + __import__("time").time(), None, None))
        self.client.flush_undelivered()
        self.assertEqual(mock_urlopen.call_count, 1)  # the queued copy is dropped, never sent
        self.assertEqual(self.client.undelivered, [])


class BridgeCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_state.sqlite"
        self.state_db = StateDatabase(self.db_path)

        self.config = ThirtiesConfig(
            telegram=TelegramConfig(
                enabled=True,
                bot_token="FAKE_TOKEN",
                allowed_chat_ids=[1001],
                notify_block_transitions=True,
            )
        )

        from tests.fixtures import at
        from thirties_core.astronomy import set_debug_time
        from thirties_core.calendar_engine import MockCalendarEngine
        set_debug_time(at("09:00"))  # a fixed workday, never the real date or calendar
        self.addCleanup(set_debug_time, None)
        self.config.general.work_days = ["mon", "tue", "wed", "thu", "fri"]  # the week the test person gave
        self.scheduler = DeterministicScheduler(
            config=self.config,
            state_db=self.state_db,
            calendar_engine=MockCalendarEngine([]),
        )

        self.mock_joplin = MagicMock()
        self.mock_joplin.fetch_tasks.return_value = []
        self.mock_joplin.fetch_active_notes.return_value = []
        self.mock_sync = MagicMock()
        self.mock_sync.pull.return_value = (True, "1 pulled")
        self.mock_sync.push.return_value = (True, "1 pushed")
        self.mock_inference = MockInferenceEngine()

        with patch.object(TelegramClient, "get_me", return_value={"username": "thirties_bot"}):
            self.bridge = ThirtiesTelegramBridge(
                config=self.config,
                scheduler=self.scheduler,
                joplin_engine=self.mock_joplin,
                inference_engine=self.mock_inference,
                sync_engine=self.mock_sync,
            )
        self.bridge.client = MagicMock()
        self.mock_sync.reset_mock()

    def tearDown(self):
        self.temp_dir.cleanup()


class TestThirtiesTelegramBridge(BridgeCase):
    def test_unauthorized_chat_rejected(self):
        self.bridge.handle_message(chat_id=9999, text="Hello")
        self.bridge.client.send_message.assert_called_once()
        args, kwargs = self.bridge.client.send_message.call_args
        self.assertIn("Unauthorized", args[1])

    def test_start_command_authorized(self):
        self.bridge.handle_message(chat_id=1001, text="/start")
        self.bridge.client.send_message.assert_called_once()
        args, kwargs = self.bridge.client.send_message.call_args
        self.assertIn("/help: ", args[1])
        self.assertIn("/now: ", args[1])

    def test_now_command(self):
        plan = self.bridge.conv_manager.day_plan
        first = plan.blocks[0]
        self.scheduler.state_db.upsert_span(EventSpan("dw", "Deep Work Code Review", first.start_dt,
                                                      first.end_dt + timedelta(minutes=30), SpanCategory.ACTIVITY))
        with patch.object(self.bridge, "_get_current_time", return_value=first.start_dt + timedelta(minutes=5)):
            self.bridge.handle_message(chat_id=1001, text="/now")
        self.bridge.client.send_message.assert_called_once()
        msg = self.bridge.client.send_message.call_args[0][1]
        self.assertEqual(msg, "Now: Deep Work Code Review\n\nThe rest of today:\n8:30 AM – Work\nFree 4:00 PM – 11:00 PM")  # what's next

    def test_day_command(self):
        self.bridge.handle_message(chat_id=1001, text="/day")
        self.bridge.client.send_message.assert_called_once()
        msg = self.bridge.client.send_message.call_args[0][1]
        self.assertIn("Schedule for", msg)
        self.assertIn("8:30 AM – 4:00 PM Work", msg)  # laid out like the assistant's whole-day replies
        self.assertIn("You're in the 9:00 AM block: Work", msg)
        self.assertNotIn("Block", msg)

    def test_new_command_starts_fresh_conversation(self):
        self.bridge.conv_manager.add_assistant_message("earlier")
        first = self.bridge.conv_manager.conversation.id
        self.bridge.handle_message(chat_id=1001, text="/new")
        self.assertEqual(self.bridge.conv_manager.history(), [])
        self.assertNotEqual(self.bridge.conv_manager.conversation and self.bridge.conv_manager.conversation.id, first)

    def test_sync_command(self):
        self.bridge.handle_message(chat_id=1001, text="/sync")
        self.mock_sync.pull.assert_called_once()
        self.mock_sync.push.assert_called_once()
        self.bridge.client.send_message.assert_called_once()
        args, kwargs = self.bridge.client.send_message.call_args
        self.assertIn("Sync Completed", args[1])

    def test_status_command(self):
        self.bridge.handle_message(chat_id=1001, text="/status")
        self.bridge.client.send_message.assert_called_once()
        args, kwargs = self.bridge.client.send_message.call_args
        msg = args[1]
        self.assertIn("Thirties System Status", msg)
        self.assertIn("Assistant", msg)

    def test_natural_conversation_routes_to_gemini(self):
        self.bridge.handle_message(chat_id=1001, text="Help me plan my afternoon")
        self.bridge.client.send_chat_action.assert_called_with(1001, "typing")
        self.bridge.client.send_message.assert_called_once()
        args, kwargs = self.bridge.client.send_message.call_args
        self.assertIn("ready to help you plan", args[1])

    def test_unpaired_bot_points_to_the_app(self):
        open_config = ThirtiesConfig(telegram=TelegramConfig(enabled=True, bot_token="FAKE_TOKEN", allowed_chat_ids=[]))
        bridge = ThirtiesTelegramBridge(config=open_config, scheduler=self.scheduler, joplin_engine=self.mock_joplin,
                                        inference_engine=self.mock_inference, sync_engine=self.mock_sync)
        bridge.client = MagicMock()
        bridge.handle_message(chat_id=777, text="what's on my schedule?")
        self.assertIn("Preferences → Phone", bridge.client.send_message.call_args[0][1])
        self.assertEqual(bridge.active_chats, set())

    def test_pairing_by_code_ignores_other_messages(self):
        from thirties_core.telegram_bridge import pair_by_code
        client = MagicMock()
        client.get_updates.side_effect = [
            [{"update_id": 1, "message": {"text": "hello", "chat": {"id": 5, "first_name": "Eve"}}}],
            [{"update_id": 2, "message": {"text": "/start 4821", "chat": {"id": 9, "first_name": "Taylor"}}}],
            [],
        ]
        self.assertEqual(pair_by_code(client, "4821", timeout=5), {"id": 9, "name": "Taylor"})
        self.assertEqual(client.send_message.call_args[0][0], 9)


class TestFormattingAndLateNotices(unittest.TestCase):
    """T3: formatting characters are escaped; C3: a notice past its moment is dropped, not sent stale."""

    def test_underscores_inside_words_stay_and_html_is_escaped(self):
        from thirties_core.telegram_bridge import telegram_html
        self.assertEqual(telegram_html("Work on photo_sorter <now> & later"), "Work on photo_sorter &lt;now&gt; &amp; later")
        self.assertEqual(telegram_html("did you get to *Taxes*? **Big** _quiet_ `x_y`"),
                         "did you get to <b>Taxes</b>? <b>Big</b> <i>quiet</i> <code>x_y</code>")
        self.assertEqual(telegram_html("- 10:30 – Work\n* not bold"), "- 10:30 – Work\n* not bold")

    @patch("urllib.request.urlopen")
    def test_replies_go_as_html_and_plain_if_telegram_cant_read_it(self, mock_urlopen):
        ok = MagicMock()
        ok.read.return_value = json.dumps({"ok": True, "result": {}}).encode("utf-8")
        bad = urllib.error.HTTPError(url="", code=400, msg="can't parse entities", hdrs={}, fp=None)
        mock_urlopen.side_effect = [bad, MagicMock(__enter__=MagicMock(return_value=ok))]
        TelegramClient("1:X").send_message(5, "photo_sorter *dev*")
        first = json.loads(mock_urlopen.call_args_list[0][0][0].data)
        second = json.loads(mock_urlopen.call_args_list[1][0][0].data)
        self.assertEqual((first["text"], first["parse_mode"]), ("photo_sorter <b>dev</b>", "HTML"))
        self.assertEqual(second, {"chat_id": 5, "text": "photo_sorter *dev*"})  # the text as written, not the HTML

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_an_expired_notice_is_dropped_not_sent_late(self, mock_urlopen, _sleep):
        client = TelegramClient("1:X")
        mock_urlopen.side_effect = [urllib.error.URLError(ConnectionResetError())] * 6
        client.send_message(5, "🔔 9:30: Shower", expires=datetime.now() - timedelta(minutes=1))
        client.send_message(5, "Logged your shower.")
        self.assertEqual(len(client.undelivered), 2)
        ok = MagicMock()
        ok.read.return_value = json.dumps({"ok": True, "result": {}}).encode("utf-8")
        mock_urlopen.side_effect = [MagicMock(__enter__=MagicMock(return_value=ok))]
        client.flush_undelivered()
        self.assertEqual(client.undelivered, [])
        body = json.loads(mock_urlopen.call_args[0][0].data)
        self.assertTrue(body["text"].endswith("Logged your shower."))  # the reply still goes, marked late
        self.assertEqual(mock_urlopen.call_count, 7)  # and the stale notice never did


class TestBridgeBursts(BridgeCase):
    """A8: quick messages sent together get one reply; /now shows what's not marked yet."""

    def test_a_burst_gets_one_reply(self):
        from tests.test_conversation import reply
        self.mock_inference.responses = [reply("Got both.")]
        updates = [{"update_id": 1, "message": {"text": "fish are fed", "chat": {"id": 1001}}},
                   {"update_id": 2, "message": {"text": "and I showered", "chat": {"id": 1001}}}]
        self.bridge.handle_updates(updates)
        self.bridge.client.send_message.assert_called_once()
        self.assertEqual(self.bridge.client.send_message.call_args[0][1], "Got both.")
        users = [m["content"] for m in self.mock_inference.call_history[0] if m["role"] == "user"
                 and not m["content"].startswith("[System check")]
        self.assertEqual(users, ["fish are fed", "and I showered"])

    def test_now_lists_whats_not_marked_yet(self):
        from tests.fixtures import at
        self.scheduler.state_db.upsert_span(EventSpan("s", "Shower", at("08:00"), at("08:15"), SpanCategory.ACTIVITY))
        self.bridge.conv_manager.refresh()
        with patch.object(self.bridge, "_get_current_time", return_value=at("09:05")):
            with patch("thirties_core.plan_tools.PlanTools._now", return_value=at("09:05")):
                self.bridge.handle_message(chat_id=1001, text="/now")
        self.assertEqual(self.bridge.client.send_message.call_args[0][1],
                         "Now: Work\n\nNothing else is planned today.\nFree 4:00 PM – 11:00 PM\n\nNot marked yet:\nShower")  # titles only, never a time


    def test_a_thumbs_up_on_the_morning_proposal_is_a_yes(self):
        # 11-05: a plain yes or a thumbs up is enough, and a 👍 reaction on the message counts too
        import json
        from tests.test_conversation import reply
        from thirties_core.telegram_bridge import YES_TARGETS_KEY
        self.scheduler.state_db.set_sync_meta(YES_TARGETS_KEY, json.dumps([[1001, 77]]))
        self.mock_inference.responses = [reply("Done.")]
        thumbs = {"chat": {"id": 1001}, "message_id": 77, "new_reaction": [{"type": "emoji", "emoji": "👍"}]}
        self.bridge.handle_updates([{"update_id": 3, "message_reaction": thumbs},
                                    {"update_id": 4, "message_reaction": {**thumbs, "message_id": 12}}])
        users = [m["content"] for m in self.mock_inference.call_history[0] if m["role"] == "user"
                 and not m["content"].startswith("[System check")]
        self.assertEqual(users[-1], "👍")
        self.assertEqual(len(self.mock_inference.call_history), 1)  # a 👍 on any other message is just a 👍


class TestEditsAndRestarts(BridgeCase):
    """An edited message is never acted on twice; where reading stopped, and replies not yet delivered, survive a
    restart."""

    def msg(self, update_id, message_id, text, edited=False):
        return {"update_id": update_id, ("edited_message" if edited else "message"):
                {"message_id": message_id, "text": text, "chat": {"id": 1001}}}

    def users(self):
        return [m["content"] for m in self.mock_inference.call_history[-1] if m["role"] == "user"
                and not m["content"].startswith("[System check")]

    def test_an_edit_to_an_answered_message_starts_no_turn(self):
        from tests.test_conversation import reply
        from thirties_core.telegram_bridge import EDIT_NOTICE
        self.mock_inference.responses = [reply("Sounds good for 5.")]
        self.bridge.handle_updates([self.msg(1, 40, "add bike tune-up at 5")])
        self.bridge.handle_updates([self.msg(2, 40, "add bike tune-up at 6", edited=True)])
        self.assertEqual(len(self.mock_inference.call_history), 1)  # the edit ran nothing
        self.assertEqual(self.bridge.client.send_message.call_args[0][1], EDIT_NOTICE)

    def test_a_typo_fix_passes_quietly(self):
        from tests.test_conversation import reply
        self.mock_inference.responses = [reply("Noted.")]
        self.bridge.handle_updates([self.msg(1, 41, "watered the tomatos")])
        sent = self.bridge.client.send_message.call_count
        self.bridge.handle_updates([self.msg(2, 41, "watered the tomatoes", edited=True)])
        self.assertEqual(len(self.mock_inference.call_history), 1)
        self.assertEqual(self.bridge.client.send_message.call_count, sent)  # nothing said

    def test_only_typing_slips_count_as_a_typo_fix(self):
        from thirties_core.telegram_bridge import _typo_fix
        for before, after in [("watered the tomatos", "watered the tomatoes"), ("feed teh cat", "feed the cat"),
                              ("finsihed the dishes", "finished the dishes")]:
            self.assertTrue(_typo_fix(before, after), after)
        for before, after in [("add bike tune-up at 5", "add bike tune-up at 6"),
                              ("move it to tuesday", "move it to thursday"), ("add the walk", "dont add the walk"),
                              ("call mom", "call tom"), ("done", "gone"), ("skip the run", "skip the gym")]:
            self.assertFalse(_typo_fix(before, after), after)

    def test_an_edit_before_the_reply_is_what_was_meant(self):
        from tests.test_conversation import reply
        self.mock_inference.responses = [reply("Sure, 4 it is.")]
        self.bridge.handle_updates([self.msg(1, 42, "move the oil change to 3"),
                                    self.msg(2, 42, "move the oil change to 4", edited=True)])
        self.assertEqual(len(self.mock_inference.call_history), 1)
        self.assertEqual(self.users()[-1], "move the oil change to 4")

    def test_an_edit_in_another_chat_is_ignored(self):
        self.bridge.handle_updates([{"update_id": 1, "edited_message": {"message_id": 9, "text": "hi there",
                                                                         "chat": {"id": 555}}}])
        self.bridge.client.send_message.assert_not_called()

    def test_reading_resumes_where_it_stopped_after_a_restart(self):
        self.bridge.client.get_updates.side_effect = [[self.msg(70, 43, "/now")], KeyboardInterrupt()]
        with patch.object(self.bridge, "handle_updates"):
            with self.assertRaises(KeyboardInterrupt):
                self.bridge.poll_forever()
        self.assertEqual(self.bridge._saved_offset(), 71)
        self.bridge.client.get_updates.side_effect = [KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.bridge.poll_forever()  # a fresh start picks up past the saved point
        self.assertEqual(self.bridge.client.get_updates.call_args.kwargs["offset"], 71)

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_replies_not_yet_delivered_survive_a_restart(self, mock_urlopen, _sleep):
        mock_urlopen.side_effect = [urllib.error.URLError(ConnectionResetError())] * 3  # never went out
        client = TelegramClient("1:X")
        client.on_undelivered = self.bridge._save_unsent
        client.send_message(1001, "Logged the dog walk.")
        self.bridge.client = TelegramClient("1:X")
        self.bridge._restore_unsent()
        self.assertEqual([u[1] for u in self.bridge.client.undelivered], ["Logged the dog walk."])
        ok = MagicMock()
        ok.read.return_value = json.dumps({"ok": True, "result": {}}).encode("utf-8")
        mock_urlopen.side_effect = [MagicMock(__enter__=MagicMock(return_value=ok))]
        self.bridge.client.on_undelivered = self.bridge._save_unsent
        self.bridge.client.flush_undelivered()
        self.assertEqual(json.loads(self.scheduler.state_db.get_setting("telegram_unsent")), [])


class TestPlainLists(unittest.TestCase):

    def test_telegram_lists_have_no_bullets(self):
        from thirties_core.telegram_bridge import plain_lists
        self.assertEqual(plain_lists("Keep:\n- Birthday cards - today\n  - nested\n*Bold* stays\n```\n- code\n```"),
                         "Keep:\nBirthday cards - today\n  nested\n*Bold* stays\n```\n- code\n```")


class TestAgentUndoMenuAndCommand(BridgeCase):

    def test_agent_undo_registered_with_underscore_when_enabled(self):
        import re
        from thirties_core import agent_demo
        from thirties_core.settings import Settings
        Settings(self.state_db).set(agent_demo.SETTING, True)
        agent_demo.forget_choice()
        self.addCleanup(agent_demo.forget_choice)
        self.bridge.client.set_my_commands.return_value = True
        self.bridge.register_commands()
        self.bridge.client.set_my_commands.assert_called_once()
        cmds = self.bridge.client.set_my_commands.call_args[0][0]
        names = [c["command"] for c in cmds]
        self.assertIn("agent_undo", names)
        for name in names:
            self.assertRegex(name, r"^[a-z0-9_]{1,32}$")

    def test_both_slash_agent_undo_forms_dispatch_cleanly(self):
        with patch.object(self.bridge.conv_manager, "send_user_message", return_value="Nothing could be taken back.") as spy:
            for cmd in ("/agent-undo", "/agent_undo", "/agent_undo@thirties_bot"):
                self.bridge.handle_message(chat_id=1001, text=cmd)
            self.assertEqual(spy.call_count, 3)
            for call in spy.call_args_list:
                self.assertEqual(call.args[0], "/agent-undo")
                self.assertEqual(call.kwargs.get("via"), "telegram")

    def test_agent_undo_undoes_a_change_end_to_end(self):
        from thirties_core.agent_demo import calls
        placed = calls.make_calls(self.bridge.conv_manager).verb(
            "place", {"title": "Repot ferns", "start": "5:00 PM", "minutes": 30, "overlap": "share"}
        )
        self.assertTrue(placed["ok"], placed)
        self.bridge.conv_manager.refresh()
        self.assertTrue(any(s.title == "Repot ferns" for s in self.bridge.conv_manager.day_plan.spans))
        self.bridge.handle_message(chat_id=1001, text="/agent_undo")
        self.bridge.client.send_message.assert_called_once()
        self.assertFalse(any(s.title == "Repot ferns" for s in self.bridge.conv_manager.day_plan.spans))


if __name__ == "__main__":
    unittest.main()
