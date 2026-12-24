"""Each "If there's time" line belongs to one day (if_time_days.py): yesterday's never shows on a new morning, planned or
not, and ends or is left over by the same rules as anything else. Invented bindery items on the Today fixture's days."""

import json
import unittest
from datetime import timedelta, timezone
from types import SimpleNamespace

from tests.fixtures import DAY, at, make_scheduler, morning_sent
from tests.test_today import TITLES, TodayTestCase
from thirties_core import if_time
from thirties_core.astronomy import set_debug_time
from thirties_core.carry import OpenPool, settle
from thirties_core.joplin_writeback import JoplinWriter
from thirties_core.lists import ListCatalog
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.plan_tools import PlanTools
from thirties_core.verbs import VerbContext, run

NEXT = DAY + timedelta(days=1)
STEP, TASK = "Oil the bone folder", "Press the marbled sheets"
ELSEWHERE = "Call the bank"  # on its own list too (the fixture's)


class DaysCase(TodayTestCase):

    def setUp(self):
        super().setUp()
        self.api.notes["n_routine"] = {"id": "n_routine", "body": f"- [ ] {STEP}\n"}
        ListCatalog(self.sched.state_db).set_role("n_routine", "routine", "Studio opening")
        self.services.joplin.fetch_active_notes.side_effect = lambda: [
            {**n, "id": nid, "title": TITLES.get(nid) or n.get("title", ""), "source_notebook": "1. Tasks"}
            for nid, n in self.api.notes.items()]
        self.db = self.sched.state_db

    def ctx(self):
        return VerbContext(scheduler=self.sched, joplin_engine=self.services.joplin,
                           writer_factory=lambda: JoplinWriter(self.sched.config, self.db, self.api), brain="gemini",
                           turn_id="turn-days", message="test", origin="assistant", plan_tools=self.t,
                           assistant_tools=self.t.assistant)

    def call(self, verb, **args):
        out = run(verb, args, self.ctx())
        self.assertTrue(out["ok"], out)
        return out

    def place(self, title):
        return self.call("place", title=title, when="if_time", overlap="leave", note="Errands/Admin")

    def on(self, day, clock="09:00"):
        """The app on ``day``, as it opens: nothing planned or reset yet."""
        set_debug_time(at(clock, (day - DAY).days))
        plan, pending = self.sched.build_day_plan(day)
        self.t = PlanTools(plan, pending, self.sched, services=self.services)
        return self.t.assistant

    def section(self, *titles, touched=None):
        """The section as it stands in Joplin; ``touched``: when the note was last changed there."""
        self.api.notes["n_today"]["body"] = "## If there's time\n" + "".join(f"- [ ] {t}\n" for t in titles)
        if touched is not None:
            self.api.notes["n_today"]["updated_time"] = int(touched.timestamp() * 1000)

    def shown(self):
        """The section as each view has it: the Agenda's list, the schedule text, and the assistant's own look."""
        listed = if_time.open_items(self.t.assistant)
        looked = [x["text"] for x in self.call("look", scope="if_time")["data"]["if_time"]]
        self.assertEqual(looked, listed)
        self.assertEqual(self.call("look", scope="schedule")["data"]["if_time"], listed)
        said = if_time.text_for(self.t.assistant)
        self.assertEqual(said, "\n\nIf there's time:\n" + "\n".join(listed) if listed else "")
        agenda = self.t.execute("if_there_is_time_items", {})
        self.assertEqual([x[2:] for x in agenda.splitlines() if x.startswith("- ")], listed)
        return listed


class ANewMorningTest(DaysCase):

    def test_yesterdays_lines_are_gone_from_an_unplanned_morning(self):
        if_time.keep(self.t.assistant, [STEP, TASK])
        self.assertEqual(self.shown(), [STEP, TASK])
        self.on(NEXT)
        self.assertEqual(self.shown(), [])
        self.assertEqual(if_time.gap_line(self.t.assistant, at("09:00", 1)), "")
        self.assertIn(TASK, self.body("n_today"))  # nothing was written for a look

    def test_whichever_way_they_were_put_there(self):
        self.place(TASK)
        self.db.upsert_span(EventSpan("a1", "Trim the boards", at("14:00"), at("14:30"), SpanCategory.TASK))
        self.db.upsert_span(EventSpan("a2", "Sort the thread", at("15:00"), at("15:30"), SpanCategory.TASK))
        self.on(DAY, "10:00")
        self.call("take_off", items=["p:a1"], to="if_time")
        self.on(DAY, "10:00")
        self.t.execute("pencil_in", {"items": ["Sort the thread"]})
        self.assertEqual(sorted(self.shown()), sorted([TASK, "Trim the boards", "Sort the thread"]))
        self.on(NEXT)
        self.assertEqual(self.shown(), [])
        morning_sent(self.db, NEXT)  # planned or not
        self.assertEqual(self.shown(), [])

    def test_lines_from_before_they_had_a_day(self):
        """The first morning after the update: nothing recorded, and Joplin says when the note last changed."""
        self.section(STEP, TASK, touched=at("20:00"))
        self.on(NEXT)
        self.assertEqual(self.shown(), [])
        self.on(NEXT, "13:00")  # a line ticked or typed later that day changes the note, never their day
        self.section(STEP, TASK, touched=at("12:30", 1))
        self.assertEqual(self.shown(), [])

    def test_lines_the_app_added_yesterday_though_the_note_changed_this_morning(self):
        from thirties_core.joplin_writeback import WriteLog
        self.section(STEP, TASK, touched=at("08:30", 1))
        WriteLog(self.db).record({"op": "add_task", "note_id": "n_today"}, "Today To-Do", True, "", "",
                                 self.body("n_today"))
        with self.db._get_connection() as conn:
            conn.execute("UPDATE joplin_writes SET at = ?", (at("17:00").isoformat(),))
        self.on(NEXT)
        self.assertEqual(self.shown(), [])

    def test_with_no_sign_of_when_they_were_added(self):
        self.section(STEP, TASK)
        self.on(NEXT)
        self.assertEqual(self.shown(), [])

    def test_hand_typed_yesterday_and_seen_then(self):
        self.section(TASK, touched=at("11:00"))
        self.on(DAY, "11:30")
        self.assertEqual(self.shown(), [TASK])
        self.section(TASK, touched=at("08:30", 1))
        self.on(NEXT)
        self.assertEqual(self.shown(), [])

    def test_late_at_night_it_is_still_the_same_day(self):
        self.place(TASK)
        self.on(DAY, "10:00")
        set_debug_time(at("01:00", 1))
        self.assertEqual(self.shown(), [TASK])

    def test_a_line_still_queued_from_yesterday(self):
        self.api.up = False
        if_time.keep(self.t.assistant, [TASK])
        self.assertEqual(if_time.open_items(self.t.assistant), [TASK])
        self.on(NEXT)
        self.assertEqual(if_time.open_items(self.t.assistant), [])


class TodaysLinesTest(DaysCase):

    def test_each_way_of_adding_one_today(self):
        self.on(NEXT)
        if_time.keep(self.t.assistant, [STEP])
        self.place(TASK)
        self.assertEqual(self.shown(), [STEP, TASK])

    def test_typed_by_hand_this_morning_beside_yesterdays(self):
        if_time.keep(self.t.assistant, [STEP])
        self.on(NEXT)
        self.section(STEP, TASK, touched=at("08:45", 1))
        self.assertEqual(self.shown(), [TASK])

    def test_typed_by_hand_after_a_look_this_morning(self):
        self.section(STEP)
        self.on(NEXT)
        self.assertEqual(self.shown(), [])
        self.section(STEP, TASK)
        self.assertEqual(self.shown(), [TASK])

    def test_typed_by_hand_once_the_day_is_reset(self):
        if_time.keep(self.t.assistant, [STEP])
        self.on(NEXT).start_the_day()
        self.section(TASK)
        self.assertEqual(self.shown(), [TASK])

    def test_adding_the_same_thing_again_makes_it_todays(self):
        for again in (lambda: if_time.keep(self.t.assistant, [TASK]), lambda: self.place(TASK)):
            with self.subTest():
                self.setUp()
                if_time.keep(self.t.assistant, [TASK])
                self.on(NEXT)
                self.assertEqual(self.shown(), [])
                again()
                self.assertEqual(self.shown(), [TASK])
                self.assertEqual(self.body("n_today").count(TASK), 1)
                self.on(NEXT + timedelta(days=1))
                self.assertEqual(self.shown(), [])

    def test_typing_the_same_thing_again_makes_it_todays(self):
        if_time.keep(self.t.assistant, [TASK])
        self.assertEqual(self.shown(), [TASK])
        self.on(NEXT)
        self.section()
        self.assertEqual(self.shown(), [])
        self.on(NEXT, "09:10")
        self.section(TASK, touched=at("09:05", 1))
        self.assertEqual(self.shown(), [TASK])

    def test_undo_takes_the_day_back_too(self):
        if_time.keep(self.t.assistant, [TASK])
        self.on(NEXT)
        out = self.place(TASK)
        self.assertEqual(self.shown(), [TASK])
        self.call("undo", id=out["undo_id"])
        self.assertEqual(self.shown(), [])


class LeftoversTest(DaysCase):

    def setUp(self):
        super().setUp()
        from thirties_core.joplin_engine import item_id
        self.home = item_id("n_errands", ELSEWHERE, 0)
        next(t for t in self.services.tasks if t.title == ELSEWHERE).id = self.home  # as the lists are read
        if_time.keep(self.t.assistant, [STEP, "Lunch", TASK, ELSEWHERE])

    def test_a_step_and_a_meal_end_and_a_task_is_left_over_with_where_it_was(self):
        out = settle(self.on(NEXT), NEXT)
        self.assertEqual(sorted(out["ended"]), sorted([STEP, "Lunch"]))
        items = {p["title"]: p for p in out["pool_items"]}
        self.assertEqual(set(items), {TASK, ELSEWHERE})
        for item in items.values():
            self.assertEqual(item["facts"]["if_time_day"], DAY.isoformat())
            self.assertTrue(item["unknown"])  # its day is over: no day by itself, like one that had a time
            self.assertNotIn("start", item)
        self.assertEqual(OpenPool(self.db).all(), {})  # the assistant files them, never Python

    def test_a_due_date_counts_as_it_does_for_anything_else(self):
        next(t for t in self.services.tasks if t.title == ELSEWHERE).due = NEXT.isoformat()
        items = {p["title"]: p for p in settle(self.on(NEXT), NEXT)["pool_items"]}
        self.assertEqual(items[ELSEWHERE]["horizon"], "today")

    def test_the_facts_say_it(self):
        from thirties_core.past_one_offs import line
        item = next(p for p in settle(self.on(NEXT), NEXT)["pool_items"] if p["title"] == TASK)
        self.assertIn("under If there's time yesterday (no set time)", line(item["facts"], NEXT))

    def morning_facts(self):
        from thirties_core.morning import leftovers_facts
        return leftovers_facts(SimpleNamespace(scheduler=self.sched, day_plan=self.t.day_plan, tools=self.t))

    def test_the_mornings_facts_and_look_carry_them(self):
        self.on(NEXT).start_the_day(keep_unhomed=True)
        text = self.morning_facts()
        for title in (TASK, ELSEWHERE):
            said = next(x for x in text.splitlines() if x.startswith(f"- {title} ("))
            self.assertIn("If there's time", said)
            self.assertIn(DAY.isoformat(), said)
        self.assertIn(f"source l:{self.home}", text)
        self.assertNotIn(STEP, text)
        self.assertNotIn("Lunch", text)
        left = {x["title"]: x for x in self.call("look", scope="leftovers")["data"]["leftovers"]}
        self.assertEqual(set(left), {TASK, ELSEWHERE})
        self.assertEqual((left[TASK]["from_day"], left[TASK]["was"]), (DAY.isoformat(), "if there's time"))
        self.call("take_off", items=[left[TASK]["id"]], to="set_aside", when="this week")  # its id works
        self.assertNotIn(TASK, self.morning_facts())
        self.assertIn(ELSEWHERE, self.morning_facts())

    def test_once_brought_back_it_is_no_leftover(self):
        self.on(NEXT).start_the_day(keep_unhomed=True)
        self.t.execute("add_to_today", {"items": [ELSEWHERE], "only_if_time": True})
        self.assertNotIn(ELSEWHERE, self.morning_facts())
        self.assertNotIn(ELSEWHERE, [x["title"] for x in self.call("look", scope="leftovers")["data"]["leftovers"]])

    def test_when_joplin_cant_be_changed_the_assistant_still_hears(self):
        self.sched.config.joplin.write_back = False
        self.on(NEXT).start_the_day(keep_unhomed=True)
        self.assertIn(ELSEWHERE, self.morning_facts())
        self.assertIsNone(self.db.get_sync_meta(f"leftovers:{NEXT.isoformat()}"))  # reading records nothing

    def test_the_morning_reset_clears_yesterdays_and_keeps_todays(self):
        self.on(NEXT)
        if_time.keep(self.t.assistant, ["Lunch", "Wax the linen thread"])  # added before the reset
        self.t.assistant.start_the_day()
        self.assertEqual([t for t in if_time.items(self.api.notes["n_today"]) if t != TASK],  # on no list: it stays
                         ["Lunch", "Wax the linen thread"])
        self.assertEqual(self.shown(), ["Lunch", "Wax the linen thread"])
        self.assertIn(f"- [ ] {ELSEWHERE}", self.body("n_errands"))

    def test_one_typed_this_morning_before_the_reset_stays(self):
        self.on(NEXT)
        self.shown()
        self.api.notes["n_today"]["body"] += "- [ ] Wax the linen thread\n"
        self.t.assistant.start_the_day()
        self.assertEqual(self.shown(), ["Wax the linen thread"])

    def test_done_yesterday_is_no_leftover(self):
        self.t.execute("if_there_is_time", {"item": ELSEWHERE, "action": "done"})
        self.on(NEXT).start_the_day(keep_unhomed=True)
        self.assertNotIn(ELSEWHERE, self.morning_facts())

    def test_joplin_closed_at_wakeup_then_readded_today_stays_when_joplin_opens(self):
        """A reset that waited for Joplin leaves what was asked for again since."""
        self.on(NEXT)
        self.t.assistant._joplin_up = lambda: False
        self.t.assistant.start_the_day(keep_unhomed=True)
        self.assertEqual(self.db.get_sync_meta(f"day_started:{NEXT.isoformat()}"), "pending")
        self.t.assistant._joplin_up = lambda: True
        if_time.keep(self.t.assistant, [ELSEWHERE])
        self.assertIn(ELSEWHERE, self.shown())
        self.t.assistant.start_the_day(keep_unhomed=True)
        self.assertIn(ELSEWHERE, self.shown())
        self.assertIn(f"- [ ] {ELSEWHERE}", self.body("n_today"))

    def test_done_earlier_in_week_does_not_hide_later_if_time_leftover(self):
        """Done on an earlier day, then wanted again: only what was finished since counts as finished."""
        self.db.upsert_span(EventSpan(
            "done-wed", ELSEWHERE, at("15:00", -1), at("15:30", -1),
            SpanCategory.TASK, status=SpanStatus.DONE, task_id=None,
            actual_end=at("15:30", -1),
        ))
        self.on(NEXT).start_the_day(keep_unhomed=True)
        self.assertIn(ELSEWHERE, self.morning_facts())
        self.assertIn(ELSEWHERE, [x["title"] for x in self.call("look", scope="leftovers")["data"]["leftovers"]])
        # Done on Thursday itself still excludes it on Friday.
        self.db.upsert_span(EventSpan(
            "done-thu", ELSEWHERE, at("16:00", 0), at("16:30", 0),
            SpanCategory.TASK, status=SpanStatus.DONE, task_id=None,
            actual_end=at("16:30", 0),
        ))
        self.assertNotIn(ELSEWHERE, self.morning_facts())
        self.assertNotIn(ELSEWHERE, [x["title"] for x in self.call("look", scope="leftovers")["data"]["leftovers"]])

    def test_same_title_as_group_child_and_under_if_time_still_reaches_leftovers(self):
        """A line in a group with the same words doesn't stand for the one under the heading."""
        self.api.notes["n_today"]["body"] = (
            f"- [ ] Rebind the atlas\n"
            f"  - [ ] {ELSEWHERE}\n"
            f"## {if_time.HEADING}\n"
            f"- [ ] {ELSEWHERE}\n"
        )
        self.on(NEXT).start_the_day(keep_unhomed=True)
        self.assertIn(ELSEWHERE, self.morning_facts())
        self.assertIn(ELSEWHERE, [x["title"] for x in self.call("look", scope="leftovers")["data"]["leftovers"]])

    def test_stale_synced_or_finished_record_does_not_hide_retyped_line(self):
        """The same words typed on a later day are that day's, whatever became of the older line."""
        from thirties_core.if_time_days import days_of, key
        from thirties_core.sync_engine import SyncEngine
        tuesday = DAY + timedelta(days=5)
        # (a) put there and finished on one computer, then typed on another five days later
        self.t.execute("if_there_is_time", {"item": ELSEWHERE, "action": "done"})
        payload = json.loads(json.dumps(SyncEngine(self.sched.config, self.db).export_sync_payload()))
        b_sched = make_scheduler()
        SyncEngine(b_sched.config, b_sched.state_db).merge_payload(payload)
        b_note = {"id": "n_today", "title": "Today",
                  "body": f"## {if_time.HEADING}\n- [ ] {ELSEWHERE}\n",
                  "updated_time": int(at("10:00", 5).timestamp() * 1000)}
        days = days_of(b_sched.state_db, b_sched.config.general, b_note, tuesday)
        self.assertEqual(days.get(key(ELSEWHERE)), tuesday)

        # (b) Ticked directly in Joplin overnight with app closed, then typed again on NEXT morning.
        self.api.notes["n_today"]["body"] = (
            f"## {if_time.HEADING}\n- [x] {TASK}\n- [ ] {TASK}\n"
        )
        self.api.notes["n_today"]["updated_time"] = int(at("10:00", 1).timestamp() * 1000)
        self.on(NEXT)
        self.assertIn(TASK, self.shown())

        # (c) Added then scheduled (given a time) before next read, then typed again later.
        self.on(DAY)
        if_time.keep(self.t.assistant, ["Oil the hinges"])
        self.t.execute("if_there_is_time", {"item": "Oil the hinges", "action": "schedule", "time": "16:00"})
        self.api.notes["n_today"]["body"] = f"## {if_time.HEADING}\n- [ ] Oil the hinges\n"
        self.api.notes["n_today"]["updated_time"] = int(at("10:00", 5).timestamp() * 1000)
        self.on(tuesday)
        self.assertIn("Oil the hinges", self.shown())

    def test_hand_typed_several_days_ago_gets_real_day_from_note_time(self):
        """Typed by hand with the app closed for days: the day the note changed, not the day before it was opened."""
        from thirties_core.if_time_days import days_of, key
        tuesday = DAY + timedelta(days=5)
        fresh = make_scheduler()
        note = {"id": "n_today", "title": "Today",
                "body": f"## {if_time.HEADING}\n- [ ] Sand the cover boards\n",
                "updated_time": int(at("14:00", 0).timestamp() * 1000)}
        days = days_of(fresh.state_db, fresh.config.general, note, tuesday, remember=False)
        self.assertEqual(days.get(key("Sand the cover boards")), DAY)


class StoredDaysTest(unittest.TestCase):

    def test_two_devices_agree_on_the_day(self):
        from thirties_core.if_time_days import IfTimeDays
        from thirties_core.scheduler import utc_now_iso
        from thirties_core.sync_engine import SyncEngine
        a, b = make_scheduler(), make_scheduler()
        IfTimeDays(a.state_db).stamp(DAY, [TASK])
        IfTimeDays(b.state_db).save([{"title": TASK.lower(), "day": NEXT.isoformat(), "source": "seen",
                                      "updated_at": utc_now_iso()}])  # worked out there, later: the added one stands
        payload = json.loads(json.dumps(SyncEngine(a.config, a.state_db).export_sync_payload()))
        other = SyncEngine(b.config, b.state_db)
        for _ in range(2):
            other.merge_payload(payload)
            self.assertEqual(IfTimeDays(b.state_db).rows()[TASK.lower()]["day"], DAY.isoformat())
        IfTimeDays(b.state_db).stamp(NEXT, [TASK])
        other.merge_payload(payload)  # an older record never wins
        self.assertEqual(IfTimeDays(b.state_db).rows()[TASK.lower()]["day"], NEXT.isoformat())

    def test_a_payload_from_an_older_version_has_none(self):
        from thirties_core.sync_engine import SyncEngine
        a = make_scheduler()
        engine = SyncEngine(a.config, a.state_db)
        payload = engine.export_sync_payload()
        payload["assistant_state"].pop("if_time_days", None)
        self.assertTrue(engine.merge_payload(payload)[0])

    def test_opened_by_several_at_once(self):
        import threading
        from thirties_core.if_time_days import IfTimeDays
        db, failed = make_scheduler().state_db, []

        def go(n):
            try:
                IfTimeDays(db).stamp(DAY, [f"Sheet {n}"])
            except Exception as e:
                failed.append(e)
        threads = [threading.Thread(target=go, args=(n,)) for n in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(failed, [])
        self.assertEqual(len(IfTimeDays(db).rows()), 8)


class OnTheClockCase(DaysCase):
    """The app over several days with a note that says when it changed, as Joplin's does: every change stamps it."""

    def setUp(self):
        super().setUp()
        from thirties_core.astronomy import get_current_time
        write = self.api.update_note

        def stamped(note_id, data):
            done = write(note_id, data)
            if done:
                self.api.notes[note_id]["updated_time"] = int(get_current_time().timestamp() * 1000)
            return done
        self.api.update_note = stamped
        self.typed("")
        from thirties_core.joplin_engine import item_id
        next(t for t in self.services.tasks if t.title == ELSEWHERE).id = item_id("n_errands", ELSEWHERE, 0)

    def typed(self, body, note="n_today"):
        """Changed by hand in Joplin, now."""
        self.api.update_note(note, {"body": body})

    def under(self, *titles, ticked=()):
        return "## If there's time\n" + "".join(f"- [x] {t}\n" for t in ticked) + "".join(f"- [ ] {t}\n" for t in titles)

    def told(self):
        """What the assistant hears about in the morning, and finds with its own look."""
        from thirties_core.morning import leftovers_facts
        text = leftovers_facts(SimpleNamespace(scheduler=self.sched, day_plan=self.t.day_plan, tools=self.t))
        facts = [x[2:].split(" (")[0] for x in text.splitlines() if x.startswith("- ")]
        looked = [x["title"] for x in self.call("look", scope="leftovers")["data"]["leftovers"]]
        self.assertEqual(sorted(facts), sorted(looked))
        return facts

    def agenda(self, action, title):
        self.t.by_hand, self.t.user_message = True, None
        return self.t.execute("if_there_is_time", {"item": title, "action": action})


class StillYesterdaysTest(OnTheClockCase):
    """A line keeps its day for as long as it stays on the note, whatever happens around it."""

    def test_ticked_off_then_asked_for_again_the_same_day_or_later(self):
        for days in (0, 3):
            with self.subTest(days=days):
                self.setUp()
                self.place(ELSEWHERE)
                self.assertEqual(self.shown(), [ELSEWHERE])
                self.on(DAY, "12:00")
                self.agenda("done", ELSEWHERE)
                self.services.tasks[:] = [t for t in self.services.tasks if t.title != ELSEWHERE]  # done: not offered
                self.assertEqual(self.shown(), [])
                again = DAY + timedelta(days=days)
                self.on(again, "15:00")
                self.place(ELSEWHERE)
                self.assertEqual(self.shown(), [ELSEWHERE])
                self.on(again + timedelta(days=1))
                self.assertEqual(self.shown(), [])
                self.t.assistant.start_the_day(keep_unhomed=True)
                self.assertEqual(self.shown(), [])
                self.assertEqual(self.told(), [ELSEWHERE])

    def test_ticked_and_typed_again_yesterday_with_the_note_changed_this_morning(self):
        self.typed(self.under(ticked=[TASK]))
        self.assertEqual(self.shown(), [])
        self.on(DAY, "19:00")
        self.typed(self.under(TASK, ticked=[TASK]))
        self.assertEqual(self.shown(), [TASK])
        self.on(NEXT, "08:10")
        self.typed(self.body("n_today") + "\n## Notes\nThe glue is low.\n")
        self.on(NEXT, "08:30")
        self.assertEqual(self.shown(), [])
        self.t.assistant.start_the_day(keep_unhomed=True)
        self.assertEqual(self.shown(), [])
        self.assertEqual(self.told(), [TASK])

    def test_back_after_weeks_away(self):
        self.typed(self.under(STEP, TASK, ELSEWHERE))
        self.assertEqual(self.shown(), [STEP, TASK, ELSEWHERE])
        self.on(DAY + timedelta(days=19), "08:10")
        self.typed(self.body("n_today") + "- [ ] Wax the linen thread\n")
        self.assertEqual(self.shown(), ["Wax the linen thread"])

    def test_a_line_nobody_files_never_turns_into_todays(self):
        self.typed(self.under(TASK))
        self.assertEqual(self.shown(), [TASK])
        for n in range(1, 21):
            self.on(DAY + timedelta(days=n), "08:30")
            self.typed(self.body("n_today"))  # something in the note changed
            self.assertEqual(self.shown(), [], n)
            self.t.assistant.start_the_day(keep_unhomed=True)
            self.assertEqual(self.shown(), [], n)
        self.assertIn(TASK, self.body("n_today"))

    def test_a_reset_that_doesnt_reach_joplin(self):
        self.typed(self.under(ELSEWHERE))
        self.assertEqual(self.shown(), [ELSEWHERE])
        self.on(NEXT)
        self.assertEqual(self.shown(), [])
        write, self.api.update_note = self.api.update_note, lambda *a, **k: False
        self.t.assistant.start_the_day(keep_unhomed=True)
        self.api.update_note = write
        self.assertIn(ELSEWHERE, self.body("n_today"))
        self.assertEqual(self.shown(), [])
        self.assertEqual(self.told(), [ELSEWHERE])

    def test_given_a_time_today_and_that_undone(self):
        for by_hand in (True, False):
            with self.subTest(by_hand=by_hand):
                self.setUp()
                self.typed(self.under(ELSEWHERE)) if by_hand else self.place(ELSEWHERE)
                self.assertEqual(self.shown(), [ELSEWHERE])
                self.on(NEXT)
                self.assertEqual(self.shown(), [])
                out = self.call("place", title=ELSEWHERE, start="17:00", minutes=30, overlap="leave")
                self.on(NEXT, "09:05")
                self.assertEqual(self.shown(), [])
                self.on(NEXT, "09:10")
                self.call("undo", id=out["undo_id"])
                self.on(NEXT, "09:15")
                self.assertIn(ELSEWHERE, if_time.items(self.api.notes["n_today"]))
                self.assertEqual(self.shown(), [])


class TypedAgainTest(OnTheClockCase):
    """The same words put there anew are a new line, whatever an older one was."""

    def test_the_ticked_one_is_elsewhere_in_the_note(self):
        self.place(TASK)
        self.assertEqual(self.shown(), [TASK])
        self.on(DAY, "21:00")
        self.typed(f"- [x] {TASK}\n")
        self.on(NEXT, "08:10")
        self.typed(f"- [x] {TASK}\n" + self.under(TASK))
        self.on(NEXT, "08:30")
        self.assertEqual(self.shown(), [TASK])
        self.t.assistant.start_the_day(keep_unhomed=True)
        self.assertEqual(self.shown(), [TASK])
        self.on(NEXT + timedelta(days=1))
        self.assertEqual(self.shown(), [])

    def test_a_tick_on_another_line_with_the_same_words_changes_nothing(self):
        both = "- [ ] Rebind the atlas\n  - [ ] {0}\n- [ ] {0}\n".format(ELSEWHERE)
        self.typed(both + self.under(ELSEWHERE))
        self.assertEqual(self.shown(), [ELSEWHERE])
        self.on(NEXT, "08:10")
        self.typed(both.replace("[ ] " + ELSEWHERE, "[x] " + ELSEWHERE) + self.under(ELSEWHERE))
        self.on(NEXT, "08:30")
        self.assertEqual(self.shown(), [])


class AskedForAgainTodayTest(OnTheClockCase):
    """Yesterday's, asked for again today and then taken off today: that was today's answer, not a leftover."""

    def test_put_on_tomorrow_or_skipped(self):
        for action in ("tomorrow", "skip", "week"):
            with self.subTest(action=action):
                self.setUp()
                self.place(ELSEWHERE)
                self.assertEqual(self.shown(), [ELSEWHERE])
                self.on(NEXT).start_the_day(keep_unhomed=True)
                self.assertEqual(self.told(), [ELSEWHERE])
                self.on(NEXT, "10:00")
                self.place(ELSEWHERE)
                self.assertEqual(self.shown(), [ELSEWHERE])
                self.on(NEXT, "11:00")
                self.agenda(action, ELSEWHERE)
                self.assertEqual(self.shown(), [])
                self.assertEqual(self.told(), [])


class InsideAGroupTest(OnTheClockCase):
    """The same words inside a group on Today: the morning reset takes off the line under the heading only."""

    def reset(self, title, **kw):
        self.typed(f"- [ ] Rebind the atlas\n  - [ ] {title}\n  - [ ] Trim the endpapers\n\n" + self.under(title))
        self.assertEqual(self.shown(), [title])
        self.on(NEXT).start_the_day(**kw)
        self.assertEqual(self.shown(), [])
        self.assertIn(f"- [ ] Rebind the atlas\n  - [ ] {title}\n  - [ ] Trim the endpapers\n", self.body("n_today"))
        return if_time.items(self.api.notes["n_today"])

    def test_one_on_a_list(self):
        self.assertEqual(self.reset(ELSEWHERE, keep_unhomed=True), [])
        self.assertEqual(self.told(), [ELSEWHERE])

    def test_a_meal(self):
        self.assertEqual(self.reset("Lunch", keep_unhomed=True), [])

    def test_one_on_no_list_is_told_by_the_line_under_the_heading(self):
        self.assertEqual(self.reset(TASK, keep_unhomed=True), [TASK])  # it stays until the assistant files it
        self.assertEqual(self.told(), [TASK])
        left = self.call("look", scope="leftovers")["data"]["leftovers"][0]
        self.assertEqual(left["path"], [if_time.HEADING])
        from thirties_core.morning import leftovers_facts
        text = leftovers_facts(SimpleNamespace(scheduler=self.sched, day_plan=self.t.day_plan, tools=self.t))
        self.assertIn(f"source {left['id']}", text)


class MovedUnderTheHeadingTest(OnTheClockCase):
    """A line the section was without is new there, wherever on Today it was before."""

    @staticmethod
    def just_after(when):
        return (when + timedelta(seconds=2)).astimezone(timezone.utc).isoformat()

    def at_the_top(self, title, clock="20:00"):
        """Thirties puts it at the top of Today that evening; its log has the write a moment after the note."""
        from thirties_core.joplin_writeback import WriteLog
        self.assertEqual(self.shown(), [])
        self.on(DAY, clock)
        self.typed(f"- [ ] {title}\n")
        WriteLog(self.db).record({"op": "add_task", "note_id": "n_today"}, "Today To-Do", True, "", "",
                                 self.body("n_today"))
        with self.db._get_connection() as conn:
            conn.execute("UPDATE joplin_writes SET at = ?", (self.just_after(at(clock)),))
        self.assertEqual(self.shown(), [])

    def test_moved_there_after_the_reset(self):
        self.at_the_top(TASK)
        self.on(NEXT, "07:45").start_the_day(keep_unhomed=True)
        self.assertEqual(self.shown(), [])
        self.on(NEXT, "08:10")
        self.typed(self.under(TASK))
        for clock in ("08:11", "15:00"):
            self.on(NEXT, clock)
            self.assertEqual(self.shown(), [TASK])
        self.assertEqual(self.told(), [])

    def test_moved_there_before_the_reset(self):
        for title in (TASK, ELSEWHERE):
            with self.subTest(title=title):
                self.setUp()
                self.at_the_top(title)
                self.on(NEXT, "08:10")
                self.typed(self.under(title))
                self.assertEqual(self.shown(), [title])
                self.t.assistant.start_the_day(keep_unhomed=True)
                self.assertEqual(self.shown(), [title])
                self.on(NEXT + timedelta(days=1), "08:30")
                self.assertEqual(self.shown(), [])

    def test_moved_there_two_days_after_it_was_typed(self):
        self.typed(f"- [ ] {TASK}\n\n" + self.under(ELSEWHERE))
        self.assertEqual(self.shown(), [ELSEWHERE])
        self.on(NEXT, "08:00")
        self.assertEqual(self.shown(), [])
        self.t.assistant.start_the_day(keep_unhomed=True)  # takes the other one off
        self.assertEqual(self.shown(), [])
        with self.db._get_connection() as conn:  # the lists are read again a moment after the section was
            conn.execute("UPDATE item_ids SET updated_at = ?", (self.just_after(at("08:00", 1)),))
        self.on(NEXT, "22:00")
        self.assertEqual(self.shown(), [])
        self.on(NEXT + timedelta(days=1), "08:10")
        self.typed(self.under(TASK))
        self.assertEqual(self.shown(), [TASK])
        self.t.assistant.start_the_day(keep_unhomed=True)
        self.assertEqual(self.shown(), [TASK])

    def test_typed_there_again_with_yesterdays_still_at_the_top(self):
        self.at_the_top(ELSEWHERE)
        self.on(NEXT, "07:40")
        self.typed(f"- [ ] {ELSEWHERE}\n\n" + self.under(ELSEWHERE))
        self.assertEqual(self.shown(), [ELSEWHERE])
        self.t.assistant.start_the_day(keep_unhomed=True)
        self.assertEqual(self.shown(), [ELSEWHERE])
        self.assertEqual(self.body("n_today").count(ELSEWHERE), 1)


class BeforeSunriseTest(OnTheClockCase):
    """From 4 AM on, after sleep, a time before sunrise belongs to the coming day (day_edges.py); before that, or
    before going to bed, it's still the night of the day that's ending."""

    def dark(self, clock):
        """The app the next morning before the day has begun: it's still on the day before."""
        set_debug_time(at(clock, 1))
        plan, pending = self.sched.build_day_plan(DAY)
        self.t = PlanTools(plan, pending, self.sched, services=self.services)
        self.assertEqual(self.t.today(), DAY)

    def all_day(self, *titles):
        """On the Agenda from sunrise on, through the reset, and gone the morning after."""
        self.on(NEXT, "07:30")
        self.assertEqual(self.shown(), list(titles))
        self.t.assistant.start_the_day(keep_unhomed=True)
        self.assertEqual(self.shown(), list(titles))
        self.assertEqual(self.told(), [])
        self.on(NEXT, "18:00")
        self.assertEqual(self.shown(), list(titles))
        self.on(NEXT + timedelta(days=1), "08:30")
        self.assertEqual(self.shown(), [])

    def test_asked_for_before_sunrise(self):
        for clock in ("04:05", "06:32"):
            for put in (lambda: self.place(ELSEWHERE), lambda: if_time.keep(self.t.assistant, [ELSEWHERE])):
                with self.subTest(clock=clock):
                    self.setUp()
                    self.dark(clock)
                    put()
                    self.assertEqual(self.shown(), [ELSEWHERE])
                    self.all_day(ELSEWHERE)

    def test_taken_off_the_plan_to_there_before_sunrise(self):
        self.db.upsert_span(EventSpan("a1", TASK, at("20:00"), at("20:30"), SpanCategory.TASK))
        self.dark("06:32")
        self.call("take_off", items=["p:a1"], to="if_time")
        self.dark("06:33")
        self.assertIn(TASK, self.shown())
        self.on(NEXT, "07:30")
        self.assertEqual(self.shown(), [TASK])

    def test_the_day_begins_right_after(self):
        self.dark("06:32")
        self.place(ELSEWHERE)
        self.call("place", title="Stretch", day=NEXT.isoformat(), start="06:45", minutes=30, overlap="leave")
        self.on(NEXT, "06:50")
        self.assertEqual(self.t.today(), NEXT)
        self.assertEqual(self.shown(), [ELSEWHERE])
        self.all_day(ELSEWHERE)

    def test_asked_for_again_before_sunrise(self):
        self.place(ELSEWHERE)
        self.dark("06:32")
        self.assertEqual(self.shown(), [ELSEWHERE])
        self.place(ELSEWHERE)
        self.assertEqual(self.body("n_today").count(ELSEWHERE), 1)
        self.all_day(ELSEWHERE)

    def test_typed_before_sunrise(self):
        for read in (True, False):  # by the app then, or only once it's light
            with self.subTest(read=read):
                self.setUp()
                self.assertEqual(self.shown(), [])
                self.dark("06:35")
                self.typed(self.under(TASK))
                if read:
                    self.dark("06:40")
                    self.assertEqual(self.shown(), [TASK])
                self.all_day(TASK)

    def test_typed_before_sunrise_beside_yesterdays(self):
        self.place(ELSEWHERE)
        self.assertEqual(self.shown(), [ELSEWHERE])
        self.dark("06:35")
        self.typed(self.body("n_today") + f"- [ ] {TASK}\n")
        self.dark("06:40")
        self.assertEqual(self.shown(), [ELSEWHERE, TASK])  # the day before hasn't ended yet
        self.on(NEXT, "07:30")
        self.assertEqual(self.shown(), [TASK])

    def test_moved_there_before_sunrise(self):
        self.assertEqual(self.shown(), [])
        self.on(DAY, "20:00")
        self.t.execute("add_to_today", {"items": [ELSEWHERE]})
        self.typed(f"- [ ] {ELSEWHERE}\n")
        for span in [s for s in self.t.day_plan.spans if s.title == ELSEWHERE]:
            self.db.delete_span(span.id)  # its time is gone; its line stays at the top of Today
        self.on(DAY, "20:05")
        self.assertEqual(self.shown(), [])
        self.dark("06:35")
        self.typed(self.under(ELSEWHERE))
        self.dark("06:40")
        self.assertEqual(self.shown(), [ELSEWHERE])
        self.all_day(ELSEWHERE)

    def test_late_at_night_it_is_for_the_day_that_is_ending(self):
        for put in (lambda: self.place(ELSEWHERE), lambda: if_time.keep(self.t.assistant, [ELSEWHERE]),
                    lambda: self.typed(self.under(ELSEWHERE))):
            with self.subTest():
                self.setUp()
                self.assertEqual(self.shown(), [])
                self.dark("01:00")
                put()
                self.dark("01:05")
                self.assertEqual(self.shown(), [ELSEWHERE])
                self.on(NEXT, "07:30")
                self.assertEqual(self.shown(), [])
                self.t.assistant.start_the_day(keep_unhomed=True)
                self.assertEqual(self.told(), [ELSEWHERE])

    def test_to_bed_after_four(self):
        for sleep in [s for s in self.t.day_plan.spans if s.category == SpanCategory.SLEEP]:
            sleep.start_dt, sleep.end_dt = at("05:00", 1), at("06:30", 1)
            self.db.upsert_span(sleep)
        for clock, stays in (("04:30", []), ("06:40", [TASK])):
            with self.subTest(clock=clock):
                self.typed("")
                self.dark(clock)
                self.place(TASK)
                self.on(NEXT, "07:30")
                self.assertEqual(self.shown(), stays)


class SameWordsAtTheTopTest(OnTheClockCase):
    """Yesterday's line at the top of Today goes at the reset, whatever was put under the heading for today."""

    def reset(self, before, *today, after=""):
        self.typed(before + after)
        self.assertEqual(self.shown(), [])
        self.on(NEXT, "07:40")
        self.typed(before + "\n" + self.under(*today) + after)
        self.assertEqual(self.shown(), list(today))
        self.t.assistant.start_the_day(keep_unhomed=True)
        self.assertEqual(self.shown(), list(today))
        return [text for text, _, _, under in if_time.lines(self.api.notes["n_today"]) if not under]

    def test_a_meal_and_a_step(self):
        self.assertEqual(self.reset(f"- [ ] Lunch\n- [ ] {STEP}\n", "Lunch", STEP), [])

    def test_a_to_do_on_a_list(self):
        self.assertEqual(self.reset(f"- [ ] {ELSEWHERE}\n", ELSEWHERE), [])

    def test_a_routines_group(self):
        self.assertEqual(self.reset(f"- [ ] Studio opening\n  - [ ] {STEP}\n", "Studio opening"), [])

    def test_below_the_heading_in_another_part_of_the_note(self):
        self.assertEqual(self.reset("", "Lunch", ELSEWHERE, after=f"## Later\n- [ ] Lunch\n- [ ] {ELSEWHERE}\n"), [])


class SpacesTest(OnTheClockCase):

    def test_two_spaces_in_a_line_typed_today(self):
        from thirties_core.placement_lists import DropBoxScopes
        self.api.notes["n_drop"] = {"id": "n_drop", "title": "Drop Box", "body": "- [ ] Mend the tape\n"}
        ListCatalog(self.db).set_role("n_drop", "dropbox", "Drop Box")
        DropBoxScopes(self.db).set("n_drop", "all")
        self.assertEqual(self.shown(), [])
        self.on(NEXT, "08:10")
        self.typed(f"- [ ] {TASK}\n\n" + self.under("Wax  the linen thread"))
        self.assertEqual(self.shown(), ["Wax  the linen thread"])
        self.t.assistant.file_unhomed_to_dropbox()
        self.assertIn(TASK, self.body("n_drop"))
        self.assertNotIn("linen", self.body("n_drop"))
        self.assertEqual(self.shown(), ["Wax  the linen thread"])


class TwoComputersTest(unittest.TestCase):
    """What Thirties recorded on one computer, met on another that has the same note."""

    def setUp(self):
        self.addCleanup(set_debug_time, None)
        self.a, self.b = make_scheduler(), make_scheduler()

    def put(self, sched, title, clock, day=DAY):
        from thirties_core.if_time_days import IfTimeDays
        set_debug_time(at(clock, (day - DAY).days))
        IfTimeDays(sched.state_db).stamp(day, [title])

    def todays(self, sched, *titles, day, clock, changed):
        """The section as ``sched`` reads it then; ``changed``: when the note last did, (clock, day)."""
        from thirties_core.if_time_days import days_of
        set_debug_time(at(clock, (day - DAY).days))
        note = {"id": "n_today", "body": f"## {if_time.HEADING}\n" + "".join(f"- [ ] {t}\n" for t in titles),
                "updated_time": int(at(changed[0], (changed[1] - DAY).days).timestamp() * 1000)}
        return [t for t, d in days_of(sched.state_db, sched.config.general, note, day).items() if d == day]

    def sync(self, payload, to):
        from thirties_core.sync_engine import SyncEngine
        SyncEngine(to.config, to.state_db).merge_payload(json.loads(json.dumps(payload)))

    def payload(self, sched):
        from thirties_core.sync_engine import SyncEngine
        return SyncEngine(sched.config, sched.state_db).export_sync_payload()

    def test_an_old_record_doesnt_come_back_at_the_next_sync(self):
        tuesday, wednesday = DAY + timedelta(days=5), DAY + timedelta(days=6)
        self.put(self.a, TASK, "09:00")
        old = self.payload(self.a)  # finished there since, but that computer never looked again
        self.sync(old, self.b)
        self.assertEqual(self.todays(self.b, day=tuesday, clock="07:40", changed=("12:00", DAY)), [])
        for _ in range(3):
            self.assertEqual(self.todays(self.b, TASK, day=tuesday, clock="08:05", changed=("08:00", tuesday)),
                             [TASK.lower()])
            self.sync(old, self.b)
        self.assertEqual(self.todays(self.b, TASK, day=wednesday, clock="08:30", changed=("08:10", wednesday)), [])

    def test_an_old_record_that_arrives_after_the_line_was_typed(self):
        tuesday = DAY + timedelta(days=5)
        self.put(self.a, TASK, "09:00")
        self.assertEqual(self.todays(self.b, day=tuesday, clock="07:40", changed=("12:00", DAY)), [])
        self.assertEqual(self.todays(self.b, TASK, day=tuesday, clock="08:05", changed=("08:00", tuesday)), [TASK.lower()])
        self.sync(self.payload(self.a), self.b)
        self.assertEqual(self.todays(self.b, TASK, day=tuesday, clock="08:10", changed=("08:00", tuesday)), [TASK.lower()])

    def test_a_finished_record_doesnt_come_back_either(self):
        from thirties_core.if_time_days import IfTimeDays
        tuesday, wednesday = DAY + timedelta(days=5), DAY + timedelta(days=6)
        self.put(self.a, TASK, "09:00")
        set_debug_time(at("12:00"))
        IfTimeDays(self.a.state_db).clear([TASK])
        old = self.payload(self.a)
        self.sync(old, self.b)
        self.assertEqual(self.todays(self.b, day=tuesday, clock="08:30", changed=("12:00", DAY)), [])
        self.assertEqual(self.todays(self.b, TASK, day=tuesday, clock="10:00", changed=("10:00", tuesday)), [TASK.lower()])
        self.sync(old, self.b)
        self.assertEqual(self.todays(self.b, TASK, day=wednesday, clock="08:30", changed=("08:10", wednesday)), [])

    def test_a_newer_record_still_counts(self):
        tuesday = DAY + timedelta(days=5)
        self.assertEqual(self.todays(self.b, TASK, day=DAY, clock="09:00", changed=("08:55", DAY)), [TASK.lower()])
        self.put(self.a, TASK, "08:00", tuesday)
        self.sync(self.payload(self.a), self.b)
        self.assertEqual(self.todays(self.b, TASK, day=tuesday, clock="08:30", changed=("08:55", DAY)), [TASK.lower()])

    def test_the_record_arrives_before_the_note(self):
        for changed in (("09:05", DAY), ("08:02", NEXT)):  # untouched since, and touched this morning
            with self.subTest(changed=changed):
                self.setUp()
                self.assertEqual(self.todays(self.b, day=DAY, clock="09:00", changed=("08:50", DAY)), [])
                self.put(self.a, STEP, "09:05")
                self.put(self.a, TASK, "09:05")
                self.sync(self.payload(self.a), self.b)
                self.assertEqual(self.todays(self.b, day=NEXT, clock="08:00", changed=("08:50", DAY)), [])
                self.assertEqual(self.todays(self.b, STEP, TASK, day=NEXT, clock="08:05", changed=changed), [])

    def test_the_first_ones_reset_leaves_what_was_asked_for_again_on_the_second(self):
        from thirties_core.if_time_days import IfTimeDays
        self.put(self.a, TASK, "09:00")
        self.sync(self.payload(self.a), self.b)
        self.put(self.b, TASK, "07:50", NEXT)
        set_debug_time(at("08:30", 1))
        IfTimeDays(self.a.state_db).clear([TASK])  # the first one still had it as yesterday's
        self.sync(self.payload(self.a), self.b)
        self.assertEqual(self.todays(self.b, TASK, day=NEXT, clock="08:35", changed=("07:50", NEXT)), [TASK.lower()])
        self.sync(self.payload(self.b), self.a)
        self.assertEqual(self.todays(self.a, TASK, day=NEXT, clock="08:40", changed=("08:35", NEXT)), [TASK.lower()])
        saturday = NEXT + timedelta(days=1)
        for sched in (self.a, self.b):
            self.assertEqual(self.todays(sched, TASK, day=saturday, clock="08:30", changed=("08:10", saturday)), [])


if __name__ == "__main__":
    unittest.main()
