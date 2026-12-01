"""Every item on the free-time lists reaches the day's options, in the lists' own order, each with what's on record
for it as dated events (last done; the last morning plan that held it and what happened afterwards; a length only
when one is known), and the week plan Thirties drew up by itself is described as such.

Invented: someone who throws pots in a garage studio and keeps a small sailboat at a club dock."""

import json
import unittest
from datetime import timedelta, timezone

from tests.fixtures import DAY, at
from tests.test_horizons import PlannerCase
from tests.test_today import TITLES, TodayTestCase
from thirties_core import plan_log
from thirties_core.astronomy import set_debug_time
from thirties_core.day_proposal import usual_minutes
from thirties_core.horizons import HorizonPlans, candidates_for_day, parse_period, period_of
from thirties_core.item_facts import Lasting
from thirties_core.lists import ListCatalog
from thirties_core.models import EventSpan, SpanCategory, SpanStatus, TaskItem

MENU, BACKLOG = "menu", "backlog"


class Note:
    """A list in the fixture: its id, title and role (None: a list the base case already has)."""

    def __init__(self, *, nid, title, role=None):
        self.nid, self.title, self.role = nid, title, role


class Item:
    """A list line in the fixture."""

    def __init__(self, *, tid, title, note):
        self.tid, self.title, self.note = tid, title, note


POT_SHELF = Note(nid="n_pots", title="Pottery shelf", role=MENU)
DOCK_DAYS = Note(nid="n_dock", title="Dock days", role=MENU)
YARD = Note(nid="n_yard", title="Boatyard", role=BACKLOG)
ERRANDS = Note(nid="n_errands", title="Errands/Admin")
TODAY = Note(nid="n_today", title="Today To-Do")

# DAY is Thursday Oct 15 2026. The menu lists, in their own order (not alphabetical).
WEDGE = Item(tid="t_wedge", title="Wedge the stoneware clay", note=POT_SHELF)
TRIM = Item(tid="t_trim", title="Trim the bud vases", note=POT_SHELF)
GLAZE = Item(tid="t_glaze", title="Glaze the test tiles", note=POT_SHELF)
MIX = Item(tid="t_mix", title="Mix a celadon batch", note=POT_SHELF)
BISQUE = Item(tid="t_bisque", title="Bisque-fire the mugs", note=POT_SHELF)
SPLICE = Item(tid="t_splice", title="Splice a new jib sheet", note=DOCK_DAYS)
TILLER = Item(tid="t_tiller", title="Oil the tiller", note=DOCK_DAYS)
MENU_ITEMS = [WEDGE, TRIM, GLAZE, MIX, BISQUE, SPLICE, TILLER]
RUDDER = Item(tid="t_rudder", title="Sand the rudder", note=YARD)
MANUAL = Item(tid="t_manual", title="Return the kiln manual", note=ERRANDS)
RACKS = Item(tid="t_racks", title="Rinse the drying racks", note=TODAY)


def logged(db, *, when, item, day, change, after=None):
    """A row in the change log at a chosen time (the log itself stamps the real clock)."""
    with db._get_connection() as conn:
        plan_log._ensure(db, conn)
        conn.execute("INSERT INTO plan_changes (at, span_id, title, plan_date, change, before, after, tool, message, "
                     "via) VALUES (?, ?, ?, ?, ?, '{}', ?, '', '', 'Day page')",
                     (when.astimezone(timezone.utc).isoformat(), "sp_" + item.tid, item.title, day.isoformat(),
                      change, json.dumps(after or {})))


class FreeTimeCase(TodayTestCase):

    def setUp(self):
        super().setUp()
        set_debug_time(at("08:45"))
        self.db = self.sched.state_db
        self.catalog = ListCatalog(self.db)
        for note in (POT_SHELF, DOCK_DAYS, YARD):
            TITLES.setdefault(note.nid, note.title)
            lines = [i for i in MENU_ITEMS + [RUDDER] if i.note is note]
            self.api.notes[note.nid] = {"id": note.nid, "body": "".join(f"- [ ] {i.title}\n" for i in lines)}
            self.catalog.set_role(note.nid, note.role, note.title)
        self.a = self.t.assistant
        self.dp = self.a.proposals

    def add(self, item, **kw):
        task = TaskItem(id=item.tid, source_notebook="1. Tasks", title=item.title, is_checkbox_item=True,
                        parent_note_title=item.note.title, parent_note_id=item.note.nid)
        self.catalog.apply([task])
        for key, value in kw.items():  # what the list line itself says (applying the roles reads it afresh)
            setattr(task, key, value)
        self.services.tasks.append(task)
        return task

    def add_pressing(self):
        self.add(MANUAL, due=(DAY + timedelta(days=2)).isoformat())
        self.add(RACKS)

    def add_menus(self):
        for item in MENU_ITEMS:
            self.add(item)

    def options(self):
        return self.t.execute("day_options", {})

    def section(self, text, item):
        """An item's lines in the free-time menu."""
        lines = text.splitlines()
        i = next(n for n, line in enumerate(lines) if line.startswith(f"- {item.title}"))
        j = i + 1
        while j < len(lines) and lines[j].startswith("  "):
            j += 1
        return lines[i:j]


class TestTheWholeList(FreeTimeCase):

    def test_every_item_reaches_the_options_in_the_lists_own_order(self):
        self.add_menus()
        text = self.options()
        menu = text.split("Free-time menu:")[1].split("\nFree time:")[0]
        heads = [line for line in menu.splitlines() if line.startswith("- ")]
        self.assertEqual([h.split(" [")[0][2:] for h in heads], [i.title for i in MENU_ITEMS])  # none cut or sorted
        for item in (GLAZE, TILLER):
            self.assertIn(f"- {item.title} [{item.note.title}] task_id={item.tid}", heads)
        self.assertNotIn("best first", menu)

    def test_the_free_time_items_take_none_of_the_other_options_places(self):
        self.add_pressing()
        before = [(c["title"], c["why"]) for c in self.dp.candidates()]
        self.assertEqual([t for t, _ in before], [MANUAL.title, RACKS.title, f"Time on {YARD.title}"])
        self.add_menus()
        after = self.dp.candidates()
        self.assertEqual([(c["title"], c["why"]) for c in after if not c.get("free_time")], before)
        self.assertEqual([c["title"] for c in after if c.get("free_time")], [i.title for i in MENU_ITEMS])
        text = self.options()
        self.assertTrue(text.startswith(f"Options, best first (each with why it's here):\n- {MANUAL.title}"), text)
        self.assertLess(text.index(f"Time on {YARD.title}"), text.index("Free-time menu:"))

    def test_python_never_calls_them_pressing_and_the_prompt_says_where_they_are(self):
        from thirties_core.day_proposal import MORNING_INSTRUCTION, PROPOSAL_TOOL_SPECS
        self.add_menus()
        self.assertNotIn("pressing", self.options().split("Free-time menu:")[1].lower())
        self.assertIn("free-time menu comes whole", MORNING_INSTRUCTION)
        self.assertIn("with a duration for each item whose length DAY OPTIONS doesn't know", MORNING_INSTRUCTION)
        spec = next(s for s in PROPOSAL_TOOL_SPECS if s["name"] == "propose_day")
        self.assertIn("needed when DAY OPTIONS shows no length for the item", spec["parameters"]["items"])


class TestWhatsOnRecord(FreeTimeCase):

    def setUp(self):
        super().setUp()
        self.add_menus()
        db = self.db

        def proposal(*, offset, made, item, start, declined=False):
            day = DAY + timedelta(days=offset)
            db.set_sync_meta(f"day_proposal:{day.isoformat()}", json.dumps({
                "items": [{"title": item.title, "task_id": item.tid, "start": at(start, offset).isoformat(),
                           "minutes": 50}],
                "why": "", "state": "declined" if declined else "applied",
                "offered_at": at(made, offset).isoformat()}))

        proposal(offset=-6, made="06:15", item=GLAZE, start="14:15")                     # Fri Oct 9, older
        proposal(offset=-5, made="06:45", item=MIX, start="18:45", declined=True)        # Sat Oct 10
        proposal(offset=-4, made="06:15", item=WEDGE, start="14:45")                     # Sun Oct 11
        proposal(offset=-3, made="06:45", item=TILLER, start="11:15")                    # Mon Oct 12
        proposal(offset=-2, made="06:15", item=SPLICE, start="16:45")                    # Tue Oct 13
        proposal(offset=-1, made="06:45", item=GLAZE, start="14:15")                     # Wed Oct 14

        # Wed: the tiles were taken off 90 minutes after the plan was shown
        logged(db, when=at("08:15", -1), item=GLAZE, day=DAY - timedelta(days=1), change="removed")
        # Tue: the jib sheet was done; its finishing time was recorded, and the mark was made a little later
        logged(db, when=at("18:45", -2), item=SPLICE, day=DAY - timedelta(days=2), change="marked done",
               after={"status": "done", "actual_end": at("18:15", -2).isoformat()})
        self.span(sid="sp_splice", item=SPLICE, start=at("16:45", -2), end=at("18:15", -2), status=SpanStatus.DONE,
                  actual_end=at("18:15", -2))
        # Mon: only a put-off record says the tiller was skipped
        monday = DAY - timedelta(days=3)
        values = [f"{TILLER.tid}|sp_til|skipped|{monday.isoformat()}", TILLER.tid, SpanStatus.SKIPPED.value,
                  monday.isoformat(), at("22:45", -3).astimezone(timezone.utc).isoformat()]
        with db._get_connection() as conn:
            conn.execute("INSERT INTO put_offs (key, task_id, kind, from_day, at) VALUES (?, ?, ?, ?, ?)", values)
        # Sun: the clay is still on that day's plan, nothing marked
        self.span(sid="sp_wedge", item=WEDGE, start=at("14:45", -4), end=at("16:15", -4))
        # done records: a done mark with its finishing time, and a done date in an item's history
        self.span(sid="sp_trim", item=TRIM, start=at("18:45", -3), end=at("20:45", -3), status=SpanStatus.DONE,
                  actual_end=at("20:45", -3))
        db.record_task_completed(MIX.tid, DAY - timedelta(days=19))
        self.text = self.options()

    def span(self, *, sid, item, start, end, status=SpanStatus.PLANNED, actual_end=None):
        self.db.upsert_span(EventSpan(id=sid, title=item.title, start_dt=start, end_dt=end,
                                      category=SpanCategory.TASK, task_id=item.tid, status=status,
                                      actual_end=actual_end))

    def test_taken_off_after_the_plan_was_shown(self):
        lines = self.section(self.text, GLAZE)
        self.assertEqual(lines[1], "  last done: no done record")
        self.assertEqual(lines[2], "  morning plans listing it (newest first):")
        self.assertEqual(lines[3], "    - Wed Oct 14, drawn up 6:45 AM, slot 2:15 PM; what followed: taken off 8:15 AM, "
                                   "90 minutes later")

    def test_every_morning_plan_that_listed_it_is_there_newest_first(self):
        lines = self.section(self.text, GLAZE)
        offers = [line for line in lines if line.startswith("    - ")]
        self.assertEqual(len(offers), 2)
        self.assertTrue(offers[0].startswith("    - Wed Oct 14, drawn up 6:45 AM"), offers)
        self.assertTrue(offers[1].startswith("    - Fri Oct 9, drawn up 6:15 AM, slot 2:15 PM; what followed: "),
                        offers)

    def test_an_offer_a_retired_rule_made_is_left_out(self):
        self.db.set_sync_meta("retired_proposals", json.dumps({(DAY - timedelta(days=1)).isoformat(): [GLAZE.tid]}))
        offers = [line for line in self.section(self.options(), GLAZE) if line.startswith("    - ")]
        self.assertEqual(len(offers), 1)  # Wed Oct 14's is gone; Fri Oct 9's stays
        self.assertTrue(offers[0].startswith("    - Fri Oct 9, drawn up 6:15 AM"), offers)
        self.assertEqual(len([line for line in self.section(self.options(), SPLICE) if line.startswith("    - ")]),
                         1)  # another item's offers are untouched

    def test_a_marker_that_cant_be_read_leaves_every_offer(self):
        self.db.set_sync_meta("retired_proposals", "not json")
        offers = [line for line in self.section(self.options(), GLAZE) if line.startswith("    - ")]
        self.assertEqual(len(offers), 2)

    def test_done_after_the_plan(self):
        self.assertEqual(self.section(self.text, SPLICE)[1:3], [
            "  last done: finished 6:15 PM, Tue Oct 13 (a done mark on the plan)",
            "  morning plans listing it (newest first):"])
        self.assertEqual(self.section(self.text, SPLICE)[3],
                         "    - Tue Oct 13, drawn up 6:15 AM, slot 4:45 PM; what followed: finished 6:15 PM, 12h later")

    def test_only_a_stored_skip_is_said_as_recorded_with_the_plans_time(self):
        self.assertEqual(self.section(self.text, TILLER)[3],
                         "    - Mon Oct 12, drawn up 6:45 AM, slot 11:15 AM; "
                         "what followed: recorded as skipped 10:45 PM, 16h later")

    def test_still_open_with_nothing_recorded(self):
        self.assertEqual(self.section(self.text, WEDGE)[3],
                         "    - Sun Oct 11, drawn up 6:15 AM, slot 2:45 PM; "
                         "what followed: still open, nothing recorded")

    def test_a_declined_plan_and_a_done_date_from_the_history(self):
        self.assertEqual(self.section(self.text, MIX)[1:3], [
            "  last done: Sat Sep 26 (from its completion history, day only)",
            "  morning plans listing it (newest first):"])
        self.assertEqual(self.section(self.text, MIX)[3],
                         "    - Sat Oct 10, drawn up 6:45 AM, slot 6:45 PM; what followed: "
                         "that plan was stored as declined, so it never reached the day")

    def test_never_in_a_morning_plan_and_a_done_mark(self):
        self.assertEqual(self.section(self.text, BISQUE)[2],
                         "  morning plans listing it: none stored (stored morning plans reach back to Fri Oct 9)")
        self.assertEqual(self.section(self.text, TRIM)[1],
                         "  last done: finished 8:45 PM, Mon Oct 12 (a done mark on the plan)")

    def test_a_proposal_older_than_the_change_log_says_so(self):
        back = plan_log.KEEP_DAYS + 5
        old = DAY - timedelta(days=back)
        self.db.set_sync_meta(f"day_proposal:{old.isoformat()}", json.dumps({
            "items": [{"title": BISQUE.title, "task_id": BISQUE.tid, "start": at("23:15", -back).isoformat(),
                       "minutes": 55}],
            "state": "applied", "offered_at": at("06:15", -back).isoformat()}))
        line = self.section(self.options(), BISQUE)[3]
        self.assertTrue(line.endswith(f"what followed: unknown, the change log keeps {plan_log.KEEP_DAYS} days"), line)


class TestLengths(FreeTimeCase):

    def setUp(self):
        super().setUp()
        self.add_menus()

    def test_a_length_only_when_one_is_known(self):
        from thirties_core.project_facts import ProjectFacts
        self.t._lasting().set(Lasting(name=MIX.title.lower(), title=MIX.title, minutes=35))
        ProjectFacts(self.db).set("estimate", SPLICE.tid, {"minutes": 55})
        text = self.options()
        self.assertEqual(self.section(text, MIX)[3], "  usual length: 35m (the user said)")
        self.assertEqual(self.section(text, SPLICE)[3], "  usual length: 55m (the user's estimate)")
        self.assertEqual(self.section(text, TILLER)[3], "  usual length: none on record; you choose it")

    def test_the_statistics_are_a_known_length(self):
        self.a.typical_duration = lambda title: 50 if title == TRIM.title else None
        text = self.options()
        self.assertEqual(self.section(text, TRIM)[3], "  usual length: about 50m (from the times recorded for it)")

    def test_the_placing_number_stays_internal_and_usual_minutes_is_as_it_was(self):
        tiller = next(c for c in self.dp.candidates() if c["title"] == TILLER.title)
        self.assertEqual(tiller["minutes"], usual_minutes(self.a, tiller["task"], TILLER.title))
        self.assertEqual(usual_minutes(self.a, None, f"Time on {YARD.title}"), 60)  # time on a project, unchanged
        from thirties_core.clock import format_duration
        lines = self.section(self.options().split("Free-time menu:")[1], TILLER)
        self.assertFalse([line for line in lines if format_duration(tiller["minutes"]) in line], lines)

    def test_a_duration_the_model_gives_is_kept(self):
        out = self.t.execute("propose_day", {"items": [dict(item=TILLER.tid, start="6:15 PM", duration="50 min")]})
        self.assertIn(TILLER.title, out)
        span = next(s for s in self.t.day_plan.spans if s.title == TILLER.title)
        self.assertEqual(span.end_dt - span.start_dt, timedelta(minutes=50))
        stored = self.dp.state(DAY)["items"][0]
        self.assertEqual(stored["minutes"], 50)

    def test_without_a_duration_it_is_still_placed(self):
        self.t.execute("propose_day", {"items": [dict(item=GLAZE.tid, start="6:45 PM")]})
        span = next(s for s in self.t.day_plan.spans if s.title == GLAZE.title)
        self.assertEqual(span.end_dt - span.start_dt, timedelta(minutes=usual_minutes(self.a, None, GLAZE.title)))
        self.assertGreaterEqual(span.start_dt, at("18:45"))


class TestTheWeekPlanSaysWhoDrewIt(PlannerCase):

    when = at("11:15", 4)  # Monday Oct 19: the new week is planned by itself

    def setUp(self):
        super().setUp()
        from thirties_core.horizons import HorizonCatalog
        for t in (self.tasks[0], self.tasks[5]):  # the door and the hall: the user said they're for a week
            HorizonCatalog(self.sched.state_db).set_item(t.id, "week", note_id=t.parent_note_id, title=t.title)
        self.notice = self.hp.offer_session()
        self.week = period_of("week", self.when.date())
        self.drawn = [r for r in HorizonPlans(self.sched.state_db).in_period(self.week) if not r["slot"]]
        set_debug_time(at("18:15", 5))  # Tuesday evening, with free time left
        self.build(at("18:15", 5).date())

    def from_week(self, cands):
        ids = {r["item_id"] for r in self.drawn}
        return {c.task_id: c.why for c in cands if c.task_id in ids and c.source == "from_plan"}

    def test_the_mornings_reason_says_thirties_drew_it_up_unconfirmed(self):
        got = self.from_week(candidates_for_day(self.t, say_who_drew=True))
        self.assertTrue(got, self.notice)
        for why in got.values():
            self.assertEqual(why, "on the week plan Thirties drew up by itself on Mon Oct 19, which the user hasn't "
                                  "confirmed")
        text = self.t.execute("day_options", {})
        self.assertIn("on the week plan Thirties drew up by itself on Mon Oct 19, which the user hasn't confirmed",
                      text)
        self.assertNotIn("from the plan for this week", text)

    def test_other_readers_keep_their_words(self):
        for why in self.from_week(candidates_for_day(self.t)).values():
            self.assertEqual(why, "from the plan for this week")

    def test_an_item_put_in_again_since_keeps_the_plain_words(self):
        door = self.tasks[0]
        self.assertIn(door.id, self.from_week(candidates_for_day(self.t, say_who_drew=True)))
        self.hp.pin(door, parse_period("this week", self.when.date()))  # set again, after the session
        got = self.from_week(candidates_for_day(self.t, say_who_drew=True))
        self.assertEqual(got[door.id], "from the plan for this week")
        self.assertIn("drew up by itself", got[self.tasks[5].id])  # the hall, untouched, still says it

    def test_a_session_from_before_the_record_was_kept(self):
        self.sched.state_db.set_sync_meta(f"horizon_drawn:{self.week.key}", "")
        got = self.from_week(candidates_for_day(self.t, say_who_drew=True))
        self.assertTrue(got)
        self.assertTrue(all("drew up by itself on Mon Oct 19" in why for why in got.values()), got)

    def test_a_plan_the_session_didnt_make_keeps_the_plain_words(self):
        for key in (f"horizon_drawn:{self.week.key}", f"horizon_session:{self.week.key}"):
            self.sched.state_db.set_sync_meta(key, "")
        for why in self.from_week(candidates_for_day(self.t, say_who_drew=True)).values():
            self.assertEqual(why, "from the plan for this week")


if __name__ == "__main__":
    unittest.main()
