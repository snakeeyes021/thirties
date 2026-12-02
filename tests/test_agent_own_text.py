"""Agent mode and the person's own text (agent_mode/own_text.py): the app's own copies on the day list change freely;
a change or removal of one of the person's own lines is held and written only once they named the line, or in a
later turn after seeing it. Regular mode is unchanged. Invented lists (a bike co-op, a kiln studio, a day list)."""

from __future__ import annotations

import json
import re
import stat

from tests.test_agent_mode import COOP, AgentModeCase
from thirties_core.agent_mode.own_text import HELD_FILE, AgentTurn, agent_turn, changed_line
from thirties_core.joplin_writeback import JoplinWriter, WriteLog
from thirties_core.lists import ListCatalog
from thirties_core.models import TaskItem
from thirties_core.today import TodayLinks

DAY_LIST = ("- [ ] Sweep the spoke bins\n"       # the app's copy of a Bike Co-op item (linked)
            "- [ ] Oil the chain tool\n"          # put on by the app's own write (the write log)
            "- [ ] Call the frame builder\n")    # typed in by the person


class OwnTextCase(AgentModeCase):

    def setUp(self) -> None:
        super().setUp()
        self.api.notes["n_day"] = {"id": "n_day", "title": "Day list", "body": DAY_LIST}
        ListCatalog(self.sched.state_db).set_role("n_day", "today", "Day list")
        home = TaskItem(id="t_sweep", source_notebook="Projects", title="Sweep the spoke bins",
                        is_checkbox_item=True, parent_note_id="n_coop", parent_note_title="Bike Co-op")
        TodayLinks(self.sched.state_db).link("Sweep the spoke bins", home)
        WriteLog(self.sched.state_db).record({"op": "add_task", "note_id": "n_day", "title": "Oil the chain tool"},
                                             "Day list", True, before="- [ ] Sweep the spoke bins\n",
                                             after="- [ ] Sweep the spoke bins\n- [ ] Oil the chain tool\n")
        self.t = self.tools()
        self.t.turn, self.t.turn_id = "[app] tidy up the lists please", "turn-1"

    def held_id(self, out: dict) -> str:
        self.assertIn("held, not written", out.get("error", ""), out)
        return re.search(r"change id ([0-9a-f]+)", out["error"]).group(1)


class TestTheAppsOwnCopies(OwnTextCase):

    def test_a_linked_copy_and_a_line_the_app_put_on_change_freely(self):
        out = self.call(self.t, "remove_line", note="Day list", line=1, expect="Sweep the spoke bins")
        self.assertTrue(out.get("ok"), out)
        out = self.call(self.t, "edit_line", note="Day list", line=1, expect="Oil the chain tool",
                        text="Oil the chain tool and the vise")
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(self.api.notes["n_day"]["body"],
                         "- [ ] Oil the chain tool and the vise\n- [ ] Call the frame builder\n")
        self.assertEqual(self.t.changed_own(), [])  # nothing of the person's changed

    def test_a_line_typed_on_the_day_list_by_the_person_is_held(self):
        out = self.call(self.t, "remove_line", note="Day list", line=3, expect="Call the frame builder")
        self.held_id(out)
        self.assertEqual(self.api.notes["n_day"]["body"], DAY_LIST)

    def test_adding_and_ticking_are_never_held(self):
        self.assertTrue(self.call(self.t, "add_line", note="Bike Co-op", text="Order rim tape").get("ok"))
        self.assertTrue(self.call(self.t, "tick_line", note="Bike Co-op", line=1).get("ok"))
        self.assertTrue(self.call(self.t, "untick_line", note="Bike Co-op", line=1).get("ok"))
        self.assertFalse((self.ws / HELD_FILE).exists() and json.loads((self.ws / HELD_FILE).read_text()))


class TestThePersonsOwnLines(OwnTextCase):

    def test_held_with_its_exact_before_and_after_nothing_written(self):
        out = self.call(self.t, "edit_line", note="Bike Co-op", line=2, expect="Patch the demo tube",
                        text="Patch both demo tubes")
        hid = self.held_id(out)
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)
        held = json.loads((self.ws / HELD_FILE).read_text())[hid]
        self.assertEqual((held["note"], held["lines"], held["after"]),
                         ("Bike Co-op", ["- [ ] Patch the demo tube"], "Patch both demo tubes"))
        self.assertEqual(stat.S_IMODE((self.ws / HELD_FILE).stat().st_mode), 0o600)

    def test_not_in_the_same_turn_without_a_quote(self):
        hid = self.held_id(self.call(self.t, "remove_line", note="Bike Co-op", line=1))
        out = self.call(self.t, "confirm_change", id=hid)
        self.assertIn("not yet", out["error"])
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)

    def test_in_a_later_turn_it_is_written_and_said(self):
        hid = self.held_id(self.call(self.t, "remove_line", note="Bike Co-op", line=1))
        self.t.turn, self.t.turn_id = "[app] yes, go ahead", "turn-2"
        out = self.call(self.t, "confirm_change", id=hid)
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(self.api.notes["n_coop"]["body"], "- [ ] Patch the demo tube\n")
        self.assertEqual(self.t.changed_own(), ["Bike Co-op: - [ ] Return the spoke wrench"])
        self.assertIn("error", self.call(self.t, "confirm_change", id=hid))  # once only

    def test_named_in_their_message_it_is_written_at_once(self):
        self.t.turn = "[app] delete return the spoke wrench from the co-op list"
        hid = self.held_id(self.call(self.t, "remove_line", note="Bike Co-op", line=1))
        out = self.call(self.t, "confirm_change", id=hid, quote="delete return the spoke wrench")
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(self.api.notes["n_coop"]["body"], "- [ ] Patch the demo tube\n")

    def test_a_quote_not_in_their_message_or_not_naming_the_line_falls_back_to_asking(self):
        self.t.turn = "[app] clear out the co-op list, the wrench is back"
        hid = self.held_id(self.call(self.t, "remove_line", note="Bike Co-op", line=1))
        out = self.call(self.t, "confirm_change", id=hid, quote="delete the spoke wrench line")
        self.assertIn("isn't in the user's message", out["error"])
        out = self.call(self.t, "confirm_change", id=hid, quote="the wrench is back")
        self.assertIn("doesn't name the line", out["error"])
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)

    def test_a_no_drops_it_at_the_end_of_the_next_turn_and_the_record_says_so(self):
        from thirties_core.agent_mode.own_text import LOG_FILE, end_turn
        hid = self.held_id(self.call(self.t, "remove_line", note="Bike Co-op", line=1))
        self.assertEqual(end_turn(self.t.own_turn()), [])  # the turn that proposed it: it waits for their answer
        self.t.turn, self.t.turn_id = "[app] no, leave it", "turn-2"
        self.assertEqual(end_turn(self.t.own_turn()), [hid])  # not confirmed in their next turn: dropped
        self.assertIn("lapsed", self.call(self.t, "confirm_change", id=hid)["error"])
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)
        events = [json.loads(line)["event"] for line in (self.ws / LOG_FILE).read_text().splitlines()]
        self.assertEqual(events, ["held", "dropped"])

    def test_a_confirmed_change_is_undone_by_agent_undo(self):
        hid = self.held_id(self.call(self.t, "edit_line", note="Bike Co-op", line=2, text="Patch both demo tubes"))
        self.t.turn_id = "turn-2"
        self.assertTrue(self.call(self.t, "confirm_change", id=hid).get("ok"))
        ok, said = self.t.undo_last()
        self.assertTrue(ok, said)
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)


class TestTheRegularToolsWritesToo(OwnTextCase):
    """A regular tool's write in an Agent mode turn goes through the same check; outside one, nothing changes."""

    def writer(self) -> JoplinWriter:
        return JoplinWriter(self.sched.config, self.sched.state_db, self.api)

    def test_a_rename_of_their_item_in_an_agent_turn_is_held(self):
        op = {"op": "rename", "note_id": "n_coop", "title": "Return the spoke wrench",
              "new_title": "Return the spoke wrench and the cone spanner"}
        token = agent_turn.set(AgentTurn("turn-9", "[app] rename it", self.ws))
        try:
            state, msg = self.writer().submit(op)
        finally:
            agent_turn.reset(token)
        self.assertEqual(state, "failed")
        self.assertIn("held, not written", msg)
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)

    def test_a_regular_remove_confirmed_in_the_same_turn_still_needs_the_drop_words(self):
        self.t.turn = "[app] the Return the spoke wrench line is on the list"  # names the line, asks nothing
        op = {"op": "remove", "note_id": "n_coop", "title": "Return the spoke wrench"}
        token = agent_turn.set(AgentTurn("turn-1", self.t.turn, self.ws))
        try:
            state, msg = self.writer().submit(op)
        finally:
            agent_turn.reset(token)
        self.assertEqual(state, "failed")
        hid = re.search(r"change id ([0-9a-f]+)", msg).group(1)
        out = self.call(self.t, "confirm_change", id=hid, quote="Return the spoke wrench")
        self.assertIn("error", out)
        self.assertEqual(self.api.notes["n_coop"]["body"], COOP)

    def test_regular_mode_is_unchanged(self):
        op = {"op": "rename", "note_id": "n_coop", "title": "Return the spoke wrench",
              "new_title": "Return the spoke wrench and the cone spanner"}
        state, _ = self.writer().submit(op)  # no Agent mode turn: written as before
        self.assertEqual(state, "done")
        self.assertIn("Return the spoke wrench and the cone spanner", self.api.notes["n_coop"]["body"])


class TestTheReplySaysIt(OwnTextCase):

    def test_reply_footer_formatting(self):
        from thirties_core.agent_mode import UNDO_COMMAND
        self.assertEqual(changed_line([]), "")
        self.assertEqual(changed_line(["Bike Co-op: - [ ] Return the spoke wrench"]),
                         f"Changed in your own lists: Bike Co-op: - [ ] Return the spoke wrench. Send {UNDO_COMMAND} "
                         "to take the last change back.")
