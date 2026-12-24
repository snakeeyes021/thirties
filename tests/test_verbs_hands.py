"""The verbs as faithful hands: routine placing, recording past times, source links, replanning past items.

Each test calls the verbs exactly as the assistant would and checks that only the named items change, that the
Today note never gains a second copy of a line, and that undo puts everything back.

Invented tasks, notes and times only.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from tests.fixtures import FakeJoplinAPI
from thirties_core.astronomy import set_debug_time
from thirties_core.calendar_engine import MockCalendarEngine
from thirties_core.config import ThirtiesConfig
from thirties_core.joplin_engine import JoplinEngine
from thirties_core.joplin_writeback import JoplinWriter
from thirties_core.lists import ListCatalog
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.plan_tools import PlanTools
from thirties_core.scheduler import DeterministicScheduler, StateDatabase
from thirties_core.verbs import VerbContext, run
from thirties_core.verbs.journal import ensure_schema as ensure_journal_schema
from thirties_core.verbs.provenance import ensure_schema as ensure_prov_schema

TZ = ZoneInfo("America/Denver")
DAY = date(2026, 10, 14)

KILN_BODY = "- [ ] Check the kiln\n- [ ] Wedge clay\n- [ ] Sweep the studio\n- [ ] Rinse the brushes\n"


def _dt(hh: int, mm: int = 0, day: date = DAY) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=TZ)


class HandsBase(unittest.TestCase):
    """A scheduler on a temp database, a fake Joplin with a list, a Today note and one routine note."""

    notes_extra: dict = {}
    clock = (9, 15)

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="thirties-hands-")
        self.addCleanup(self._td.cleanup)
        self.addCleanup(set_debug_time, None)
        set_debug_time(_dt(*self.clock))
        self.db = StateDatabase(Path(self._td.name) / "state.sqlite")
        ensure_journal_schema(self.db)
        ensure_prov_schema(self.db)
        self.cfg = ThirtiesConfig()
        self.cfg.general.timezone = "America/Denver"
        self.cfg.joplin.write_back = True
        self.cfg.joplin.api_token = "test-token"
        self.sched = DeterministicScheduler(self.cfg, self.db, MockCalendarEngine([]))
        notes = {
            "note-errands": {"id": "note-errands", "title": "Errands", "parent_id": "nb1",
                             "body": "- [ ] Return library books\n- [ ] Buy stamps\n"},
            "note-today": {"id": "note-today", "title": "Today", "parent_id": "nb1", "body": ""},
            "note-kiln": {"id": "note-kiln", "title": "Kiln room", "parent_id": "nb1", "body": KILN_BODY},
        }
        notes.update({k: dict(v) for k, v in self.notes_extra.items()})
        self.api = FakeJoplinAPI(notes)
        self.api.folders = {"nb1": {"id": "nb1", "title": "Lists"}}
        self.je = JoplinEngine(self.cfg)
        self.je.api_client = self.api
        self.je.fetch_active_notes = lambda: [dict(v) for v in self.api.notes.values()]
        cat = ListCatalog(self.db)
        cat.set_role("note-errands", "list", title="Errands")
        cat.set_role("note-today", "today", title="Today")
        cat.set_role("note-kiln", "routine", title="Kiln room")
        self.set_roles(cat)
        plan, pending = self.sched.build_day_plan(DAY)
        self.pt = PlanTools(plan, pending, self.sched)
        self.ctx = VerbContext(
            scheduler=self.sched, joplin_engine=self.je,
            writer_factory=lambda: JoplinWriter(self.cfg, self.db, self.api),
            brain="gemini", turn_id="turn-hands", message="test turn", origin="assistant",
            plan_tools=self.pt, assistant_tools=self.pt.assistant,
        )

    def set_roles(self, cat: ListCatalog) -> None:
        pass

    # --- helpers ---

    def call(self, verb: str, args: dict) -> dict:
        r = run(verb, args, self.ctx)
        self.assertTrue(r["ok"], f"{verb}({args}) failed: {r}")
        return r

    def body(self, note_id: str) -> str:
        return self.api.notes[note_id]["body"]

    def lines(self, note_id: str) -> list:
        return [ln for ln in self.body(note_id).splitlines() if ln.strip()]

    def spans_titled(self, title: str, day: date = DAY) -> list:
        lo = _dt(0, 0, day)
        return [s for s in self.db.get_spans_between(lo, lo + timedelta(days=1, hours=6)) if s.title == title]

    def seed(self, sid: str, title: str, start: datetime, end: datetime, *, cat=SpanCategory.TASK, **kw) -> EventSpan:
        sp = EventSpan(id=sid, title=title, start_dt=start, end_dt=end, category=cat, **kw)
        self.db.upsert_span(sp)
        return sp

    def line_id(self, note_id: str, text: str) -> str:
        from thirties_core.verbs.plan import NoteIndex

        index = NoteIndex(self.ctx)
        hit = [ln for ln in index.lines if ln.note_id == note_id and ln.text == text]
        self.assertEqual(len(hit), 1, f"{text!r} in {note_id}: {hit}")
        return hit[0].id


# ----------------------------------------------------------------------------
# 1. routine place without a name, routine week with morning hours
# ----------------------------------------------------------------------------

class RoutineNameAndWeek(HandsBase):
    def test_place_without_name_uses_the_only_routine(self):
        r = self.call("routine", {"op": "place", "parts": [{"start": "10:00", "steps": ["Check the kiln"]}]})
        self.assertTrue(r["undo_id"])
        self.assertEqual(len(self.spans_titled("Check the kiln")), 1)

    def test_place_with_make_room_moves_clashing_flexible_item(self):
        self.seed("errand", "Buy stamps", _dt(10, 0), _dt(10, 30))
        r = self.call("routine", {"op": "place", "name": "Kiln room", "overlap": "make_room",
                                  "parts": [{"start": "10:00", "steps": ["Check the kiln", "Wedge clay"]}]})
        self.assertTrue(r["undo_id"])
        self.assertEqual(len(self.spans_titled("Check the kiln")), 1)
        self.assertEqual(len(self.spans_titled("Wedge clay")), 1)
        moved = self.db.get_span("errand")
        self.assertGreaterEqual(moved.start_dt, _dt(10, 30))

    def test_place_without_name_refuses_cleanly_when_two_routines(self):
        self.api.notes["note-garden"] = {"id": "note-garden", "title": "Garden round", "parent_id": "nb1",
                                         "body": "- [ ] Water the beds\n"}
        ListCatalog(self.db).set_role("note-garden", "routine", title="Garden round")
        r = run("routine", {"op": "place", "parts": [{"start": "10:00", "steps": ["Check the kiln"]}]}, self.ctx)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "bad_args")
        self.assertIn("needs 'name'", r["error"]["message"])
        self.assertEqual(self.spans_titled("Check the kiln"), [])

    def test_week_reads_morning_hours_as_24_hour(self):
        r = self.call("routine", {"op": "week", "refresh_untouched": False,
                                  "week": {"mon": {"work": "10:00-18:00"}, "tue": {"work": "11:30-19:30"}}})
        week = self.cfg.general.week
        self.assertEqual(week["mon"]["work_start_thirty"], 20)
        self.assertEqual(week["mon"]["work_end_thirty"], 35)
        self.assertEqual(week["tue"]["work_start_thirty"], 23)
        self.assertEqual(week["tue"]["work_end_thirty"], 38)
        self.assertTrue(r["notes"])

    def test_week_refuses_impossible_hours(self):
        r = run("routine", {"op": "week", "refresh_untouched": False, "week": {"mon": {"work": "10:00-25:00"}}},
                self.ctx)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "bad_args")


# ----------------------------------------------------------------------------
# 2. routine place again: Today lines reused, links kept
# ----------------------------------------------------------------------------

class RoutinePlaceAgain(HandsBase):
    PART1 = ["Check the kiln", "Wedge clay"]
    PART2 = ["Sweep the studio", "Rinse the brushes"]

    def place(self, start: str, steps: list) -> dict:
        return self.call("routine", {"op": "place", "name": "Kiln room", "parts": [{"start": start, "steps": steps}]})

    def assert_no_duplicate_lines(self):
        lines = [ln.strip() for ln in self.lines("note-today")]
        self.assertEqual(len(lines), len(set(lines)), f"duplicate Today lines:\n{self.body('note-today')}")

    def test_parts_placed_separately_then_moved_leave_one_line_each(self):
        self.place("10:00", self.PART1)
        self.place("14:00", self.PART2)
        moved = self.place("15:00", self.PART2)
        self.assert_no_duplicate_lines()
        body = self.body("note-today")
        self.assertEqual(body.count("Kiln room"), 1, body)
        for step in self.PART1 + self.PART2:
            self.assertEqual(body.count(step), 1, body)
            self.assertEqual(len([s for s in self.spans_titled(step) if s.status == SpanStatus.PLANNED]), 1)
        sweep = next(s for s in self.spans_titled("Sweep the studio") if s.status == SpanStatus.PLANNED)
        self.assertEqual(sweep.start_dt, _dt(15, 0))

        # every step's Today line points at its routine-note line
        from thirties_core.today import TodayLinks

        links = TodayLinks(self.db)
        for step in self.PART1 + self.PART2:
            self.assertEqual(links.home_of(step)["home_id"], self.line_id("note-kiln", step))

        # recording each step done ticks exactly its own Today line
        for step in self.PART1 + self.PART2:
            sp = next(s for s in self.spans_titled(step) if s.status == SpanStatus.PLANNED)
            set_debug_time(sp.end_dt + timedelta(minutes=1))
            self.call("record", {"item": f"p:{sp.id}", "status": "done"})
            self.assertIn(f"- [x] {step}", self.body("note-today"))
        self.assertNotIn("- [ ] Check", self.body("note-today"))
        self.assertNotIn("- [ ] Sweep", self.body("note-today"))
        self.assertEqual(self.body("note-kiln"), KILN_BODY, "routine note must never be written")
        self.assertTrue(moved["undo_id"])

    def test_move_undo_round_trip(self):
        self.place("10:00", self.PART1)
        self.place("14:00", self.PART2)
        before = self.body("note-today")
        moved = self.place("16:00", self.PART2)
        self.assertEqual(self.body("note-today"), before, "moving a part must not touch Today's lines")
        self.call("undo", {"id": moved["undo_id"]})
        sweep = [s for s in self.spans_titled("Sweep the studio") if s.status == SpanStatus.PLANNED]
        self.assertEqual([s.start_dt for s in sweep], [_dt(14, 0)])
        self.assertEqual(self.body("note-today"), before)
        self.assert_no_duplicate_lines()


# ----------------------------------------------------------------------------
# 3. record: a past completion time, and a start already on the record
# ----------------------------------------------------------------------------

class RecordPastTimes(HandsBase):
    clock = (16, 0)

    def setUp(self):
        super().setUp()
        self.seed("memo", "Draft budget memo", _dt(14, 0), _dt(15, 0))
        self.seed("other", "Fold laundry", _dt(15, 0), _dt(15, 30))

    def test_at_sets_the_end(self):
        r = self.call("record", {"item": "p:memo", "status": "done", "at": "2:30 PM"})
        sp = self.db.get_span("memo")
        self.assertEqual(sp.status, SpanStatus.DONE)
        self.assertEqual(sp.actual_end, _dt(14, 30))
        self.assertEqual(self.db.get_span("other").start_dt, _dt(15, 0), "no other item moves")
        self.call("undo", {"id": r["undo_id"]})
        sp = self.db.get_span("memo")
        self.assertEqual((sp.status, sp.actual_end, sp.start_dt), (SpanStatus.PLANNED, None, _dt(14, 0)))

    def test_at_in_24_hour_form(self):
        self.call("record", {"item": "p:memo", "status": "done", "at": "15:20"})
        self.assertEqual(self.db.get_span("memo").actual_end, _dt(15, 20))

    def test_minutes_ago_sets_the_end(self):
        self.call("record", {"item": "p:memo", "status": "done", "minutes_ago": 25})
        self.assertEqual(self.db.get_span("memo").actual_end, _dt(15, 35))

    def test_minutes_ago_zero_is_now(self):
        self.call("record", {"item": "p:memo", "status": "done", "minutes_ago": 0})
        self.assertEqual(self.db.get_span("memo").actual_end, _dt(16, 0))

    def test_two_end_times_are_refused(self):
        r = run("record", {"item": "p:memo", "status": "done", "at": "14:30", "minutes_ago": 5}, self.ctx)
        self.assertFalse(r["ok"])
        self.assertEqual(self.db.get_span("memo").status, SpanStatus.PLANNED)

    def test_future_at_is_refused(self):
        r = run("record", {"item": "p:memo", "status": "done", "at": "17:30"}, self.ctx)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "bad_time")

    def test_recorded_start_is_kept_when_the_end_is_given(self):
        self.call("record", {"item": "p:memo", "status": "started", "started_at": "14:10"})
        for key, value, end in (("ended_at", "15:40", _dt(15, 40)), ("at", "3:40 PM", _dt(15, 40)),
                                ("minutes_ago", 20, _dt(15, 40))):
            with self.subTest(key=key):
                r = self.call("record", {"item": "p:memo", "status": "done", key: value})
                sp = self.db.get_span("memo")
                self.assertEqual(sp.actual_start, _dt(14, 10), "the recorded start must not move")
                self.assertEqual(sp.actual_end, end)
                self.assertEqual(sp.time_source, "reported")
                self.call("undo", {"id": r["undo_id"]})
                self.assertEqual(self.db.get_span("memo").actual_start, _dt(14, 10))
                self.assertEqual(self.db.get_span("memo").status, SpanStatus.PLANNED)

    def test_recorded_start_is_kept_with_no_times(self):
        self.call("record", {"item": "p:memo", "status": "started", "started_at": "14:10"})
        self.call("record", {"item": "p:memo", "status": "done"})
        sp = self.db.get_span("memo")
        self.assertEqual(sp.actual_start, _dt(14, 10))
        self.assertEqual(sp.actual_end, _dt(15, 10))

    def test_no_recorded_start_still_uses_planned_length(self):
        self.call("record", {"item": "p:memo", "status": "done", "ended_at": "15:40"})
        sp = self.db.get_span("memo")
        self.assertEqual(sp.actual_start, _dt(14, 0))  # ran long from its planned start
        self.assertEqual(sp.actual_end, _dt(15, 40))

    def test_recorded_start_after_the_end_falls_back(self):
        self.call("record", {"item": "p:memo", "status": "started", "started_at": "15:50"})
        self.call("record", {"item": "p:memo", "status": "done", "at": "15:30"})
        sp = self.db.get_span("memo")
        self.assertEqual(sp.actual_end, _dt(15, 30))
        self.assertLess(sp.actual_start, sp.actual_end)


# ----------------------------------------------------------------------------
# 4. source links, direct vs session, the Today parent, Work overlaps
# ----------------------------------------------------------------------------

class SourceLinks(HandsBase):
    notes_extra = {
        "note-menu": {"id": "note-menu", "title": "Weekend menu", "parent_id": "nb1",
                      "body": "- [ ] Bake rye bread\n- [ ] Simmer lentil soup\n"},
    }
    clock = (20, 0)

    def set_roles(self, cat):
        cat.set_role("note-menu", "menu", title="Weekend menu")

    def setUp(self):
        super().setUp()
        self.books = self.line_id("note-errands", "Return library books")
        self.stamps = self.line_id("note-errands", "Buy stamps")

    def placed(self, r: dict) -> EventSpan:
        sid = next(c["id"][2:] for c in r["changed"] if c["kind"] == "plan" and c.get("change") == "added")
        return self.db.get_span(sid)

    def place(self, **args) -> EventSpan:
        args.setdefault("overlap", "leave")
        args.setdefault("start", "18:00")
        args.setdefault("minutes", 30)
        return self.placed(self.call("place", args))

    # --- validation ---

    def test_bad_sources_are_refused(self):
        for args, why in (
            ({"source": "x:123", "title": "Errand run"}, "source refs"),
            ({"source": [f"l:{self.books}", f"l:{self.stamps}"]}, "needs title"),
            ({"source": f"l:{self.books}", "line": f"l:{self.stamps}"}, "not both"),
        ):
            with self.subTest(args=args):
                r = run("place", {"overlap": "leave", "start": "18:00", **args}, self.ctx)
                self.assertFalse(r["ok"])
                self.assertIn(why, r["error"]["message"])

    # --- one line, a group of lines, a whole note ---

    def test_single_line_source_defaults_safely_and_direct_ticks_it(self):
        sp = self.place(source=f"l:{self.books}")
        self.assertEqual((sp.title, sp.task_id), ("Return library books", self.books))
        r = self.call("record", {"item": f"p:{sp.id}", "status": "done"})
        self.assertIn("- [ ] Return library books", self.body("note-errands"))
        self.assertIn("- [x] Return library books", self.body("note-today"))
        self.assertTrue(any("stays open by default" in n for n in r["notes"]), r["notes"])
        # Explicitly passing relation='direct' finishes the source line
        self.call("undo", {"id": r["undo_id"]})
        self.call("record", {"item": f"p:{sp.id}", "status": "done", "relation": "direct"})
        self.assertIn("- [x] Return library books", self.body("note-errands"))

    def test_slice_of_a_big_item_as_session_keeps_the_line_open(self):
        sp = self.place(source=f"l:{self.books}", title="Sort the library books", relation="session")
        self.assertIn("- [ ] Sort the library books", self.body("note-today"))
        r = self.call("record", {"item": f"p:{sp.id}", "status": "done"})
        self.assertIn("- [ ] Return library books", self.body("note-errands"))
        self.assertIn("- [x] Sort the library books", self.body("note-today"))
        self.assertTrue(any("source stays open" in n for n in r["notes"]), r["notes"])
        # a second session the same day is allowed
        self.place(source=f"l:{self.books}", title="Sort the library books", relation="session", start="19:00")
        # finished for good: the line is ticked
        sp2 = self.spans_titled("Sort the library books")[-1]
        self.call("record", {"item": f"p:{sp2.id}", "status": "done", "tick_source": True})
        self.assertIn("- [x] Return library books", self.body("note-errands"))

    def test_group_of_lines_defaults_to_session_and_never_ticks_them(self):
        sp = self.place(source=[f"l:{self.books}", f"l:{self.stamps}"], title="Errand run")
        self.assertIsNone(sp.task_id)
        before = self.body("note-errands")
        r = self.call("record", {"item": f"p:{sp.id}", "status": "done"})
        self.assertEqual(self.body("note-errands"), before)
        self.assertIn("- [x] Errand run", self.body("note-today"))
        self.call("undo", {"id": r["undo_id"]})
        self.assertIn("- [ ] Errand run", self.body("note-today"))
        self.assertEqual(self.db.get_span(sp.id).status, SpanStatus.PLANNED)

    def test_group_of_lines_direct_ticks_each_named_line(self):
        sp = self.place(source=[f"l:{self.books}", f"l:{self.stamps}"], title="Errand run", relation="direct")
        r = self.call("record", {"item": f"p:{sp.id}", "status": "done"})
        self.assertIn("- [x] Return library books", self.body("note-errands"))
        self.assertIn("- [x] Buy stamps", self.body("note-errands"))
        self.call("undo", {"id": r["undo_id"]})
        self.assertIn("- [ ] Return library books", self.body("note-errands"))
        self.assertIn("- [ ] Buy stamps", self.body("note-errands"))

    def test_whole_note_is_never_ticked(self):
        sp = self.place(source="n:note-errands", title="Errands block")
        before = self.body("note-errands")
        r = self.call("record", {"item": f"p:{sp.id}", "status": "done", "tick_source": True})
        self.assertEqual(self.body("note-errands"), before)
        self.assertTrue(any("never ticked" in n for n in r["notes"]), r["notes"])

    def test_sources_and_relation_go_with_undo(self):
        from thirties_core.verbs.plan import SpanSources

        r = self.call("place", {"overlap": "leave", "start": "18:00", "minutes": 30, "title": "Errand run",
                                "source": [f"l:{self.books}", "n:note-errands"], "relation": "session"})
        sp = self.placed(r)
        self.assertEqual(SpanSources(self.db).get(sp.id),
                         {"refs": [f"l:{self.books}", "n:note-errands"], "relation": "session"})
        self.call("undo", {"id": r["undo_id"]})
        self.assertIsNone(SpanSources(self.db).get(sp.id))

    # --- session vs direct on a single line ---

    def test_menu_line_without_relation_stays_open_by_default(self):
        bread = self.line_id("note-menu", "Bake rye bread")
        sp = self.place(line=f"l:{bread}")
        r = self.call("record", {"item": f"p:{sp.id}", "status": "done"})
        self.assertIn("- [ ] Bake rye bread", self.body("note-menu"))
        self.assertIn("- [x] Bake rye bread", self.body("note-today"))
        self.assertTrue(any("stays open by default" in n for n in r["notes"]), r["notes"])

    def test_menu_line_as_session_stays_open(self):
        bread = self.line_id("note-menu", "Bake rye bread")
        sp = self.place(line=f"l:{bread}", relation="session")
        self.call("record", {"item": f"p:{sp.id}", "status": "done"})
        self.assertIn("- [ ] Bake rye bread", self.body("note-menu"))
        self.assertIn("- [x] Bake rye bread", self.body("note-today"))

    def test_tick_source_false_leaves_the_line_open(self):
        sp = self.place(line=f"l:{self.stamps}", relation="direct")
        self.call("record", {"item": f"p:{sp.id}", "status": "done", "tick_source": False})
        self.assertIn("- [ ] Buy stamps", self.body("note-errands"))
        self.assertIn("- [x] Buy stamps", self.body("note-today"))

    def test_plain_line_leaves_source_open_until_direct_or_tick_source(self):
        sp = self.place(line=f"l:{self.stamps}")
        r = self.call("record", {"item": f"p:{sp.id}", "status": "done"})
        self.assertIn("- [ ] Buy stamps", self.body("note-errands"))
        self.assertIn("- [x] Buy stamps", self.body("note-today"))
        self.call("undo", {"id": r["undo_id"]})
        self.call("record", {"item": f"p:{sp.id}", "status": "done", "tick_source": True})
        self.assertIn("- [x] Buy stamps", self.body("note-errands"))

    def test_record_relation_overrides_how_it_was_placed(self):
        sp = self.place(line=f"l:{self.stamps}", relation="direct")
        self.call("record", {"item": f"p:{sp.id}", "status": "done", "relation": "session"})
        self.assertIn("- [ ] Buy stamps", self.body("note-errands"))

    def test_line_only_record_leaves_source_open_by_default(self):
        r = self.call("record", {"item": f"l:{self.stamps}", "status": "done"})
        self.assertIn("- [ ] Buy stamps", self.body("note-errands"))
        self.assertTrue(any("stays open by default" in n for n in r["notes"]), r["notes"])
        self.call("record", {"item": f"l:{self.stamps}", "status": "done", "relation": "direct"})
        self.assertIn("- [x] Buy stamps", self.body("note-errands"))

    def test_direct_done_closes_earlier_open_copies(self):
        yday = DAY - timedelta(days=1)
        self.seed("old1", "Buy stamps", _dt(11, 0, yday), _dt(11, 30, yday), task_id=self.stamps)
        self.seed("old2", "Buy stamps", _dt(9, 0, yday - timedelta(days=1)), _dt(9, 30, yday - timedelta(days=1)),
                  task_id=self.stamps, status=SpanStatus.SKIPPED)
        self.seed("other", "Return library books", _dt(12, 0, yday), _dt(12, 30, yday), task_id=self.books)
        sp = self.place(line=f"l:{self.stamps}", relation="direct")
        r = self.call("record", {"item": f"p:{sp.id}", "status": "done"})
        self.assertEqual(self.db.get_span("old1").status, SpanStatus.UNKNOWN)
        self.assertEqual(self.db.get_span("old2").status, SpanStatus.UNKNOWN)
        self.assertEqual(self.db.get_span("other").status, SpanStatus.PLANNED, "another item is never touched")
        left = self.call("look", {"scope": "leftovers"})["data"]["leftovers"]
        self.assertNotIn("Buy stamps", [x["title"] for x in left])
        self.call("undo", {"id": r["undo_id"]})
        self.assertEqual(self.db.get_span("old1").status, SpanStatus.PLANNED)
        self.assertEqual(self.db.get_span("old2").status, SpanStatus.SKIPPED)

    def test_without_direct_earlier_copies_stay(self):
        yday = DAY - timedelta(days=1)
        self.seed("old1", "Buy stamps", _dt(11, 0, yday), _dt(11, 30, yday), task_id=self.stamps)
        sp = self.place(line=f"l:{self.stamps}")
        self.call("record", {"item": f"p:{sp.id}", "status": "done"})
        self.assertEqual(self.db.get_span("old1").status, SpanStatus.PLANNED)

    # --- Work overlaps: a fact, never a refusal ---

    def test_work_overlap_is_reported_as_a_fact(self):
        self.seed("wk", "Work", _dt(13, 0), _dt(17, 0), cat=SpanCategory.WORK)
        r = self.call("place", {"title": "Call the bank", "start": "16:00", "minutes": 30, "overlap": "leave"})
        self.assertIn("overlaps Work (13:00-17:00)", r["notes"])
        r2 = self.call("place", {"title": "Tidy desk", "start": "17:00", "minutes": 30, "overlap": "leave"})
        self.assertFalse([n for n in r2["notes"] if "13:00-17:00" in n], r2["notes"])


class TodayParent(HandsBase):
    clock = (12, 0)

    def setUp(self):
        super().setUp()
        self.call("routine", {"op": "place", "name": "Kiln room",
                              "parts": [{"start": "10:00", "steps": ["Check the kiln", "Wedge clay"]}]})
        self.kiln = self.spans_titled("Check the kiln")[0]
        self.clay = self.spans_titled("Wedge clay")[0]

    def test_done_and_skipped_children_tick_the_parent(self):
        self.call("record", {"item": f"p:{self.kiln.id}", "status": "done"})
        self.assertIn("- [ ] Kiln room", self.body("note-today"))
        r = self.call("record", {"item": f"p:{self.clay.id}", "status": "skipped"})
        body = self.body("note-today")
        self.assertIn("    - [x] Wedge clay - skipped", body)
        self.assertIn("- [x] Kiln room", body)
        self.assertEqual(self.body("note-kiln"), KILN_BODY)
        self.call("undo", {"id": r["undo_id"]})
        body = self.body("note-today")
        self.assertIn("    - [ ] Wedge clay", body)
        self.assertIn("- [ ] Kiln room", body)

    def test_all_done_ticks_the_parent(self):
        self.call("record", {"item": f"p:{self.clay.id}", "status": "done"})
        self.call("record", {"item": f"p:{self.kiln.id}", "status": "done"})
        self.assertIn("- [x] Kiln room", self.body("note-today"))

    def test_all_skipped_leaves_the_parent_open(self):
        self.call("record", {"item": f"p:{self.clay.id}", "status": "skipped"})
        self.call("record", {"item": f"p:{self.kiln.id}", "status": "skipped"})
        body = self.body("note-today")
        self.assertIn("- [x] Check the kiln - skipped", body)
        self.assertIn("- [ ] Kiln room", body)

    def test_open_after_skip_restores_the_line_and_parent(self):
        self.call("record", {"item": f"p:{self.kiln.id}", "status": "done"})
        self.call("record", {"item": f"p:{self.clay.id}", "status": "skipped"})
        self.call("record", {"item": f"p:{self.clay.id}", "status": "open"})
        body = self.body("note-today")
        self.assertIn("    - [ ] Wedge clay\n", body)
        self.assertNotIn("skipped", body)
        self.assertIn("- [ ] Kiln room", body)

    def test_open_after_done_reopens_the_parent(self):
        self.call("record", {"item": f"p:{self.kiln.id}", "status": "done"})
        self.call("record", {"item": f"p:{self.clay.id}", "status": "done"})
        self.call("record", {"item": f"p:{self.clay.id}", "status": "open"})
        body = self.body("note-today")
        self.assertIn("    - [ ] Wedge clay", body)
        self.assertIn("- [ ] Kiln room", body)

    def test_line_ref_record_done_and_skipped_close_parent(self):
        kiln_lid = self.line_id("note-today", "Check the kiln")
        clay_lid = self.line_id("note-today", "Wedge clay")
        self.call("record", {"item": f"l:{clay_lid}", "status": "skipped"})
        self.assertIn("    - [x] Wedge clay - skipped", self.body("note-today"))
        self.assertIn("- [ ] Kiln room", self.body("note-today"))
        self.call("record", {"item": f"l:{kiln_lid}", "status": "done"})
        body = self.body("note-today")
        self.assertIn("    - [x] Check the kiln", body)
        self.assertIn("- [x] Kiln room", body)


# ----------------------------------------------------------------------------
# 6. replan: past items the assistant names (or all of them) move into the range
# ----------------------------------------------------------------------------

class ReplanPast(HandsBase):
    clock = (14, 10)

    def setUp(self):
        super().setUp()
        self.seed("memo", "Draft budget memo", _dt(10, 0), _dt(11, 0))
        self.seed("garden", "Water garden", _dt(12, 0), _dt(12, 30))
        self.seed("done", "Fold laundry", _dt(11, 0), _dt(11, 30), status=SpanStatus.DONE)
        self.seed("later", "Call the bank", _dt(16, 0), _dt(16, 30))

    def test_past_items_stay_by_default(self):
        self.call("replan", {"mode": "relayout", "from": "15:00", "until": "19:00"})
        self.assertEqual(self.db.get_span("memo").start_dt, _dt(10, 0))
        self.assertEqual(self.db.get_span("garden").start_dt, _dt(12, 0))

    def test_named_past_item_moves_into_the_range(self):
        r = self.call("replan", {"mode": "relayout", "from": "15:00", "until": "19:00", "include": ["p:garden"]})
        g = self.db.get_span("garden")
        self.assertGreaterEqual(g.start_dt, _dt(15, 0))
        self.assertLessEqual(g.end_dt, _dt(19, 0))
        self.assertEqual(self.db.get_span("memo").start_dt, _dt(10, 0), "an item not named stays")
        self.call("undo", {"id": r["undo_id"]})
        self.assertEqual(self.db.get_span("garden").start_dt, _dt(12, 0))

    def test_include_past_moves_every_unmarked_past_item(self):
        r = self.call("replan", {"mode": "relayout", "from": "15:00", "until": "19:00", "include_past": True})
        for sid in ("memo", "garden"):
            sp = self.db.get_span(sid)
            self.assertGreaterEqual(sp.start_dt, _dt(15, 0), sid)
            self.assertLessEqual(sp.end_dt, _dt(19, 0), sid)
        self.assertEqual(self.db.get_span("done").start_dt, _dt(11, 0), "a done item never moves")
        spans = sorted((self.db.get_span(s) for s in ("memo", "garden", "later")), key=lambda s: s.start_dt)
        for a, b in zip(spans, spans[1:]):
            self.assertLessEqual(a.end_dt, b.start_dt, "moved items don't land on each other")
        self.call("undo", {"id": r["undo_id"]})
        self.assertEqual(self.db.get_span("memo").start_dt, _dt(10, 0))
        self.assertEqual(self.db.get_span("garden").start_dt, _dt(12, 0))

    def test_include_past_respects_keep_and_started(self):
        self.call("record", {"item": "p:memo", "status": "started", "started_at": "10:05"})
        self.call("replan", {"mode": "relayout", "from": "15:00", "until": "19:00", "include_past": True,
                             "keep": ["p:garden"]})
        self.assertEqual(self.db.get_span("garden").start_dt, _dt(12, 0))
        self.assertEqual(self.db.get_span("memo").start_dt, _dt(10, 0))


class ExactTimeExceptionTests(HandsBase):
    """Non-calendar items stay on half-hour blocks unless explicitly marked exact_time."""

    def test_place_change_and_facts_toggle_exact_time_with_undo(self):
        from thirties_core.facts import SpanFacts

        placed = self.call("place", {"title": "Catch the evening train", "start": "18:15", "minutes": 30,
                                     "overlap": "leave", "exact_time": True})
        sid = next(c["id"][2:] for c in placed["changed"] if c["kind"] == "plan")
        self.assertTrue(SpanFacts(self.db).get(sid).exact_time)

        sched_view = self.call("look", {"scope": "schedule"})
        self.assertIn("6:15–6:45 PM – Catch the evening train", sched_view["data"]["text"])
        plan_view = self.call("look", {"scope": "plan"})
        row = next(i for i in plan_view["data"]["items"] if i["id"] == f"p:{sid}")
        self.assertTrue(row.get("facts", {}).get("exact_time"))

        cleared = self.call("change", {"item": f"p:{sid}", "exact_time": False})
        self.assertFalse(SpanFacts(self.db).get(sid).exact_time)
        sched_view = self.call("look", {"scope": "schedule"})
        self.assertIn("6:00–7:00 PM – Catch the evening train", sched_view["data"]["text"])

        self.call("undo", {"id": cleared["undo_id"]})
        self.assertTrue(SpanFacts(self.db).get(sid).exact_time)

        self.call("facts", {"item": f"p:{sid}", "clear": ["exact_time"]})
        self.assertFalse(SpanFacts(self.db).get(sid).exact_time)


class AdHocHomingAndCleanResetTests(HandsBase):
    """Ad-hoc tasks get a Drop Box home (never meals/breaks, never an arbitrary list); direct Today lines surface first."""

    def test_place_title_task_homes_on_dropbox_while_meal_or_break_does_not(self):
        from thirties_core.assistant_tools import Services
        from thirties_core.lists import ListCatalog
        from thirties_core.placement_lists import DropBoxScopes
        from thirties_core.plan_tools import PlanTools
        from thirties_core.today import TodayLinks

        self.api.notes["note-dropbox"] = {
            "id": "note-dropbox",
            "title": "Drop Box",
            "parent_id": "nb1",
            "body": "- [ ] Check tire gauge\n",
        }
        ListCatalog(self.db).set_role("note-dropbox", "dropbox", "Drop Box")
        DropBoxScopes(self.db).set("note-dropbox", "all")

        # Ephemeral one-day activities (meals, breaks) must NOT be homed on Drop Box
        self.call("place", {"title": "Lunch", "start": "12:30", "minutes": 30, "overlap": "leave"})
        self.call("place", {"title": "Coffee break", "start": "15:00", "minutes": 30,
                            "category": "activity", "overlap": "leave"})
        self.assertNotIn("Lunch", self.body("note-dropbox"))
        self.assertNotIn("Coffee break", self.body("note-dropbox"))
        plan, pending = self.sched.build_day_plan(DAY)
        pt = PlanTools(plan, pending, self.sched, services=Services.for_db(self.db, [], self.je))
        self.assertNotIn("Lunch", pt.assistant.unhomed_today_lines())
        self.assertNotIn("Coffee break", pt.assistant.unhomed_today_lines())

        # Ad-hoc task marked category="task" DOES get homed on Drop Box
        placed = self.call("place", {"title": "Order spare gaskets", "start": "16:00", "minutes": 30,
                                     "category": "task", "overlap": "leave"})
        self.assertIn("- [ ] Order spare gaskets", self.body("note-dropbox"))
        self.assertIn("- [ ] Order spare gaskets", self.body("note-today"))
        link = TodayLinks(self.db).home_of("Order spare gaskets")
        self.assertIsNotNone(link)
        self.assertEqual(link["home_note_id"], "note-dropbox")

        # Undo takes back both the Today copy and the Drop Box home line
        self.call("undo", {"id": placed["undo_id"]})
        self.assertNotIn("Order spare gaskets", self.body("note-dropbox"))
        self.assertNotIn("Order spare gaskets", self.body("note-today"))

        # "If there's time" is always a task and gets homed on Drop Box too
        self.call("place", {"title": "Look into bike racks", "when": "if_time", "overlap": "leave"})
        self.assertIn("- [ ] Look into bike racks", self.body("note-dropbox"))

        # Next morning reset: ephemeral activities clear off Today without landing on Drop Box,
        # while the homed task survives safely on Drop Box
        next_day = DAY + timedelta(days=1)
        set_debug_time(_dt(8, 30, next_day))
        next_plan, next_pending = self.sched.build_day_plan(next_day)
        next_pt = PlanTools(next_plan, next_pending, self.sched, services=Services.for_db(self.db, [], self.je))
        next_pt.assistant.start_the_day(next_day)
        self.assertNotIn("Lunch", self.body("note-today"))
        self.assertNotIn("Coffee break", self.body("note-today"))
        self.assertNotIn("Lunch", self.body("note-dropbox"))
        self.assertNotIn("Coffee break", self.body("note-dropbox"))
        self.assertIn("- [ ] Look into bike racks", self.body("note-dropbox"))

    def test_place_task_without_a_list_or_catch_all_names_the_lists_and_writes_nothing(self):
        before = self.body("note-errands")
        r = run("place", {"title": "Order spare gaskets", "start": "16:00", "minutes": 30,
                          "category": "task", "overlap": "leave"}, self.ctx)
        self.assertFalse(r["ok"])
        self.assertIn("Errands [n:note-errands]", str(r))
        self.assertEqual(self.body("note-errands"), before)
        self.assertNotIn("gaskets", self.body("note-today"))
        self.assertEqual(self.spans_titled("Order spare gaskets"), [])

    def test_gemini_path_homes_new_tasks_on_dropbox_and_skips_ephemeral_activities(self):
        from thirties_core.assistant_tools import Services
        from thirties_core.lists import ListCatalog
        from thirties_core.placement_lists import DropBoxScopes
        from thirties_core.plan_tools import PlanTools
        from thirties_core.today import TodayLinks

        self.api.notes["note-dropbox"] = {
            "id": "note-dropbox",
            "title": "Drop Box",
            "parent_id": "nb1",
            "body": "",
        }
        ListCatalog(self.db).set_role("note-dropbox", "dropbox", "Drop Box")
        DropBoxScopes(self.db).set("note-dropbox", "all")
        self.db.set_sync_meta(f"day_started:{DAY.isoformat()}", "done")
        plan, pending = self.sched.build_day_plan(DAY)
        pt = PlanTools(plan, pending, self.sched, services=Services.for_db(self.db, [], self.je))
        pt.user_message = "Put Lunch at 12:30, Order spare gaskets at 4:00, and Oil the chain if there's time"

        pt.execute("add_event", {"title": "Lunch", "start": "12:30 PM", "duration": "30 minutes", "category": "activity"})
        self.assertNotIn("Lunch", self.body("note-dropbox"))

        pt.execute("add_event", {"title": "Order spare gaskets", "start": "4:00 PM", "duration": "30 minutes", "category": "task"})
        self.assertIn("- [ ] Order spare gaskets", self.body("note-dropbox"))
        self.assertIn("- [ ] Order spare gaskets", self.body("note-today"))
        link = TodayLinks(self.db).home_of("Order spare gaskets")
        self.assertIsNotNone(link)
        self.assertEqual(link["home_note_id"], "note-dropbox")

        pt.execute("add_to_today", {"items": ["Oil the chain"], "only_if_time": True, "because": "Oil the chain"})
        self.assertIn("- [ ] Oil the chain", self.body("note-dropbox"))

    def test_online_reset_surfaces_direct_today_line_before_filing_and_offline_uses_dropbox_only(self):
        from thirties_core.assistant_tools import Services
        from thirties_core.lists import ListCatalog
        from thirties_core.placement_lists import DropBoxScopes
        from thirties_core.plan_tools import PlanTools

        self.api.notes["note-dropbox"] = {
            "id": "note-dropbox",
            "title": "Drop Box",
            "parent_id": "nb1",
            "body": "",
        }
        ListCatalog(self.db).set_role("note-dropbox", "dropbox", "Drop Box")
        DropBoxScopes(self.db).set("note-dropbox", "all")
        from thirties_core.models import TaskItem
        self.api.notes["note-today"]["body"] = "- [ ] Buy stamps\n- [ ] Tighten saddle bolt\n"
        plan, pending = self.sched.build_day_plan(DAY)
        tasks = [TaskItem(id="t_stamps", source_notebook="Lists", title="Buy stamps", is_checkbox_item=True,
                          parent_note_id="note-errands", parent_note_title="Errands", list_role="list")]
        pt = PlanTools(plan, pending, self.sched, services=Services.for_db(self.db, tasks, self.je))

        # Online reset drops homed lines while leaving unhomed ones visible to the model first
        pt.assistant.start_the_day(DAY, keep_unhomed=True)
        self.assertNotIn("Buy stamps", self.body("note-today"))
        self.assertIn("- [ ] Tighten saddle bolt", self.body("note-today"))
        self.assertNotIn("Tighten saddle bolt", self.body("note-dropbox"))
        self.assertIn("Tighten saddle bolt", pt.assistant.unhomed_today_lines())

        # Offline fallback moves remaining unhomed lines to Drop Box only (never Errands)
        pt.assistant.file_unhomed_to_dropbox(DAY)
        self.assertNotIn("Tighten saddle bolt", self.body("note-today"))
        self.assertIn("- [ ] Tighten saddle bolt", self.body("note-dropbox"))
        self.assertNotIn("Tighten saddle bolt", self.body("note-errands"))

    def test_gemma_uncategorized_place_is_never_dropped_at_morning_reset(self):
        from thirties_core.assistant_tools import Services
        from thirties_core.lists import ListCatalog
        from thirties_core.placement_lists import DropBoxScopes
        from thirties_core.plan_tools import PlanTools

        self.api.notes["note-dropbox"] = {
            "id": "note-dropbox",
            "title": "Drop Box",
            "parent_id": "nb1",
            "body": "",
        }
        ListCatalog(self.db).set_role("note-dropbox", "dropbox", "Drop Box")
        DropBoxScopes(self.db).set("note-dropbox", "all")
        self.ctx.brain = "gemma"
        self.call("place", {"title": "Buy batteries", "start": "16:00", "minutes": 30, "overlap": "leave"})
        self.assertIn("- [ ] Buy batteries", self.body("note-today"))

        # Next morning online reset keeps Gemma's uncategorized item visible (never dropped as ephemeral)
        next_day = DAY + timedelta(days=1)
        set_debug_time(_dt(8, 30, next_day))
        next_plan, next_pending = self.sched.build_day_plan(next_day)
        next_pt = PlanTools(next_plan, next_pending, self.sched, services=Services.for_db(self.db, [], self.je))
        next_pt.assistant.start_the_day(next_day, keep_unhomed=True)
        self.assertIn("- [ ] Buy batteries", self.body("note-today"))
        self.assertIn("Buy batteries", next_pt.assistant.unhomed_today_lines())

        # Offline fallback files it safely to Drop Box rather than losing it
        next_pt.assistant.file_unhomed_to_dropbox(next_day)
        self.assertNotIn("Buy batteries", self.body("note-today"))
        self.assertIn("- [ ] Buy batteries", self.body("note-dropbox"))

    def test_offline_reset_without_dropbox_never_picks_arbitrary_list(self):
        from thirties_core.assistant_tools import Services
        from thirties_core.plan_tools import PlanTools

        self.api.notes["note-today"]["body"] = "- [ ] Tighten saddle bolt\n"
        before_errands = self.body("note-errands")
        plan, pending = self.sched.build_day_plan(DAY)
        pt = PlanTools(plan, pending, self.sched, services=Services.for_db(self.db, [], self.je))

        pt.assistant.start_the_day(DAY)
        self.assertEqual(self.body("note-errands"), before_errands)
        self.assertIn("- [ ] Tighten saddle bolt", self.body("note-today"))


class IfTimePromotionAndExclusion(HandsBase):
    """Placing an item onto today moves any If there's time line out of that heading, and look never
    shows a planned or Not marked yet item under If there's time."""
    clock = (11, 0)

    def setUp(self):
        super().setUp()
        self.api.notes["note-today"]["updated_time"] = int(_dt(10, 30).timestamp() * 1000)  # typed there this morning

    def test_place_moves_if_time_line_out_of_heading_by_title(self):
        self.api.notes["note-today"]["body"] = "- [ ] Draft outline\n\n## If there's time\n- [ ] Tune cello\n"
        self.call("place", {"title": "Tune cello", "category": "task", "start": "14:00", "minutes": 30,
                            "overlap": "leave"})
        body = self.body("note-today")
        before_heading, _, after_heading = body.partition("## If there's time")
        self.assertIn("- [ ] Tune cello", before_heading)
        self.assertNotIn("Tune cello", after_heading)

    def test_place_moves_if_time_line_out_of_heading_by_line_ref(self):
        self.api.notes["note-today"]["body"] = "- [ ] Draft outline\n\n## If there's time\n- [ ] Oil hinges\n"
        look_it = self.call("look", {"scope": "if_time"})["data"]["if_time"]
        ref = next(x["line"] for x in look_it if x["text"] == "Oil hinges")
        self.call("place", {"line": ref, "start": "15:00", "minutes": 30, "overlap": "leave"})
        body = self.body("note-today")
        before_heading, _, after_heading = body.partition("## If there's time")
        self.assertIn("- [ ] Oil hinges", before_heading)
        self.assertNotIn("Oil hinges", after_heading)

    def test_look_schedule_and_if_time_exclude_past_unmarked_planned_items(self):
        self.api.notes["note-today"]["body"] = "## If there's time\n- [ ] Bake sourdough\n- [ ] Polish brass\n"
        self.seed("bake-1", "Bake sourdough", _dt(9, 30), _dt(10, 0))  # past & unmarked at 11:00
        sched = self.call("look", {"scope": "schedule"})["data"]
        self.assertIn("Not Marked Yet:\nBake sourdough", sched["text"])
        self.assertEqual(sched["if_time"], ["Polish brass"])
        if_part = sched["text"].split("If there's time:")[1]
        self.assertIn("Polish brass", if_part)
        self.assertNotIn("Bake sourdough", if_part)
        scope_it = self.call("look", {"scope": "if_time"})["data"]["if_time"]
        self.assertEqual([x["text"] for x in scope_it], ["Polish brass"])


class BeforeTodayPoolSync(HandsBase):
    """Placing, moving, or finishing an item clears it from Before today's OpenPool (undo restores it),
    and take_off(to='set_aside') accepts a proposed timeframe."""
    clock = (11, 0)

    def test_place_clears_open_pool_and_undo_restores_it(self):
        from thirties_core.carry import OpenPool

        pool = OpenPool(self.db)
        pool.add([{"title": "Varnish desk", "horizon": "week", "when": "this week"}], DAY - timedelta(days=1))
        self.assertIn("varnish desk", pool.all(DAY))

        r = self.call("place", {"title": "Varnish desk", "category": "task", "start": "14:00", "minutes": 30,
                                "overlap": "leave"})
        self.assertNotIn("varnish desk", pool.all(DAY))

        self.call("undo", {"id": r["undo_id"]})
        self.assertIn("varnish desk", pool.all(DAY))

    def test_change_to_today_and_record_done_clear_open_pool(self):
        from thirties_core.carry import OpenPool

        pool = OpenPool(self.db)
        pool.add([
            {"title": "Patch awning", "horizon": "week", "when": "tomorrow"},
            {"title": "Mend lantern", "horizon": "week", "when": "this week"},
        ], DAY - timedelta(days=1))
        old_span = self.seed("awn-1", "Patch awning", _dt(15, 0, DAY - timedelta(days=1)),
                             _dt(15, 30, DAY - timedelta(days=1)))
        self.call("change", {"item": f"p:{old_span.id}", "day": DAY.isoformat(), "start": "15:00"})
        self.assertNotIn("patch awning", pool.all(DAY))

        done_span = self.seed("lan-1", "Mend lantern", _dt(10, 0), _dt(10, 30))
        self.api.notes["note-today"]["body"] = "- [ ] Mend lantern\n"
        self.call("record", {"item": f"p:{done_span.id}", "status": "done", "relation": "direct"})
        self.assertNotIn("mend lantern", pool.all(DAY))

    def test_take_off_set_aside_records_proposed_when_and_why(self):
        from thirties_core.carry import OpenPool

        sp = self.seed("vio-1", "Tune violin", _dt(16, 0), _dt(16, 30))
        self.call("take_off", {"items": [f"p:{sp.id}"], "to": "set_aside", "when": "next week",
                               "why": "rainy weekend"})
        rec = OpenPool(self.db).all(DAY)["tune violin"]
        self.assertEqual(rec["when"], "next week")
        self.assertEqual(rec["why"], "rainy weekend")
        self.assertFalse(rec.get("unknown", False))
        self.assertFalse(rec.get("settled", False))

    def test_take_off_updates_open_pool_item_by_title(self):
        from thirties_core.carry import DROPPED, OpenPool

        pool = OpenPool(self.db)
        pool.add([{"title": "Wax skis", "task_id": "", "horizon": "week", "when": "not marked yet",
                   "unknown": True}], since=DAY - timedelta(days=1))
        self.call("take_off", {"items": ["Wax skis"], "to": "set_aside", "when": "tomorrow",
                               "why": "after errands"})
        rec = pool.all(DAY)["wax skis"]
        self.assertEqual(rec["when"], "tomorrow")
        self.assertEqual(rec["why"], "after errands")
        self.assertFalse(rec.get("unknown", False))
        self.call("take_off", {"items": ["Wax skis"], "to": "dropped"})
        self.assertNotIn("wax skis", pool.all(DAY))
        rec = pool.all()["wax skis"]
        self.assertEqual(rec["horizon"], DROPPED)
        self.assertTrue(rec.get("settled", False))

    def test_take_off_past_span_set_aside_reports_changed_and_survives_reconcile_by_task_id(self):
        from thirties_core.assistant_tools import Services
        from thirties_core.joplin_engine import checklist_tasks
        from thirties_core.plan_tools import PlanTools

        self.api.notes["note-errands"]["body"] = "- [ ] Reseal cellar window (needs 2 hours of daylight)\n"
        tasks = checklist_tasks("note-errands", "Errands", "Lists", self.api.notes["note-errands"]["body"], [])
        t_win = tasks[0]
        y_sp = self.seed("y-win", "Reseal cellar window", _dt(15, 0) - timedelta(days=1),
                         _dt(17, 0) - timedelta(days=1), task_id=t_win.id)
        rep = self.call("take_off", {"items": [f"p:{y_sp.id}"], "to": "set_aside",
                                     "when": "tomorrow", "why": "needs 2h daylight"})
        self.assertTrue(any(c.get("kind") == "before_today" and c.get("title") == "Reseal cellar window"
                            for c in rep["changed"]), rep)
        self.assertNotIn("no changes", rep["summary"])
        # Reconcile matches by task_id even when span title is shorter than the raw Joplin line.
        plan, pending = self.sched.build_day_plan(DAY)
        tools = PlanTools(plan, pending, self.sched, services=Services.for_db(self.db, tasks, self.je))
        tools.assistant.before.reconcile()
        rows = tools.assistant.before.rows()["keep"]
        self.assertEqual([r["title"] for r in rows], ["Reseal cellar window"])
        self.assertEqual(rows[0]["when"], "tomorrow")

    def test_take_off_set_aside_when_today_keeps_today_proposal_on_before_today(self):
        from thirties_core.assistant_tools import Services
        from thirties_core.carry import TODAY, OpenPool
        from thirties_core.joplin_engine import checklist_tasks
        from thirties_core.plan_tools import PlanTools

        self.api.notes["note-errands"]["body"] = "- [ ] File permit renewal\n"
        tasks = checklist_tasks("note-errands", "Errands", "Lists", self.api.notes["note-errands"]["body"], [])
        y_sp = self.seed("y-perm", "File permit renewal", _dt(15, 0) - timedelta(days=1),
                         _dt(15, 30) - timedelta(days=1), task_id=tasks[0].id)
        self.call("take_off", {"items": [f"p:{y_sp.id}"], "to": "set_aside",
                               "when": "today", "why": "calendar full"})
        rec = OpenPool(self.db).all(DAY)["file permit renewal"]
        self.assertEqual(rec["horizon"], TODAY)
        self.assertEqual(rec["when"], "today")
        plan, pending = self.sched.build_day_plan(DAY)
        tools = PlanTools(plan, pending, self.sched, services=Services.for_db(self.db, tasks, self.je))
        rows = tools.assistant.before.rows()["keep"]
        self.assertEqual([(r["title"], r["when"], r["at"]) for r in rows],
                         [("File permit renewal", "today", None)])



class NewTaskListTests(HandsBase):
    """A new task is filed on the list the assistant names; a drop box never takes another notebook's things."""

    notes_extra = {"note-bench": {"id": "note-bench", "title": "Bench inbox", "parent_id": "nb2",
                                  "body": "- [ ] Sort the drill bits\n"}}

    def set_roles(self, cat):
        cat.set_role("note-bench", "dropbox", title="Bench inbox")

    def place(self, **args):
        return {"title": "Order spare gaskets", "start": "16:00", "minutes": 30, "overlap": "leave", **args}

    def test_a_named_list_files_the_task_in_one_call_and_links_it(self):
        from thirties_core.today import TodayLinks

        placed = self.call("place", self.place(note="Errands"))
        self.assertIn("- [ ] Order spare gaskets", self.body("note-errands"))
        self.assertIn("- [ ] Order spare gaskets", self.body("note-today"))
        self.assertNotIn("gaskets", self.body("note-bench"))
        self.assertEqual(TodayLinks(self.db).home_of("Order spare gaskets")["home_note_id"], "note-errands")
        self.assertTrue(self.spans_titled("Order spare gaskets")[0].task_id)
        self.call("undo", {"id": placed["undo_id"]})
        self.assertNotIn("gaskets", self.body("note-errands"))

    def test_a_notebook_drop_box_never_takes_an_unnamed_task(self):
        r = run("place", self.place(category="task"), self.ctx)
        self.assertFalse(r["ok"])
        self.assertIn("Bench inbox [n:note-bench] (drop box)", str(r))
        self.assertNotIn("gaskets", self.body("note-bench"))

    def test_its_own_notebooks_drop_box_can_be_named(self):
        self.call("place", self.place(note="n:note-bench"))
        self.assertIn("- [ ] Order spare gaskets", self.body("note-bench"))

    def test_a_drop_box_set_to_cover_everything_takes_it(self):
        from thirties_core.placement_lists import DropBoxScopes

        DropBoxScopes(self.db).set("note-bench", "all")
        self.call("place", self.place(category="task"))
        self.assertIn("- [ ] Order spare gaskets", self.body("note-bench"))

    def test_note_is_refused_for_routines_and_activities(self):
        for args in (self.place(note="Kiln room"), self.place(note="Errands", category="activity")):
            r = run("place", args, self.ctx)
            self.assertFalse(r["ok"], r)
        self.assertNotIn("gaskets", self.body("note-errands"))

if __name__ == "__main__":
    unittest.main()


class FilingWhatIsAlreadyOnToday(HandsBase):
    """A line typed straight on Today, then filed on a list by a verb, is one item: linked, ticked together,
    never written on Today twice."""

    notes_extra = {"note-today": {"id": "note-today", "title": "Today", "parent_id": "nb1",
                                  "body": "- [ ] Oil the hinges\n- [ ] Patch the roof\n"}}

    def assertTwins(self, title: str) -> None:
        from thirties_core.today import TodayLinks
        link = TodayLinks(self.db).home_of(title)
        self.assertIsNotNone(link, title)
        self.assertEqual(link["home_note_id"], "note-errands")
        self.assertEqual(self.lines("note-today").count(f"- [ ] {title}"), 1)
        self.call("lists", {"op": "tick", "line": f"l:{link['home_id']}"})
        self.assertIn(f"- [x] {title}", self.body("note-errands"))
        self.assertIn(f"- [x] {title}", self.body("note-today"))

    def test_place_with_a_list_links_the_line_already_on_today(self):
        self.call("place", {"title": "Oil the hinges", "note": "Errands", "start": "16:00", "minutes": 30,
                            "overlap": "leave"})
        self.assertTwins("Oil the hinges")

    def test_adding_to_a_list_links_the_line_already_on_today(self):
        self.call("lists", {"op": "add", "note": "Errands", "text": "Patch the roof"})
        self.assertTwins("Patch the roof")

    def test_a_plain_line_or_one_added_to_today_itself_links_nothing(self):
        from thirties_core.today import TodayLinks
        self.call("lists", {"op": "add", "note": "Errands", "text": "Oil the hinges", "checkbox": False})
        self.call("lists", {"op": "add", "note": "Today", "text": "Patch the roof"})
        self.assertIsNone(TodayLinks(self.db).home_of("Oil the hinges"))
        self.assertIsNone(TodayLinks(self.db).home_of("Patch the roof"))

    def test_scheduling_it_with_no_list_says_it_has_none(self):
        from thirties_core.verbs import plan
        from unittest.mock import patch
        with patch.object(plan, "joplin_allowed", return_value=True):
            r = self.call("place", {"title": "Oil the hinges", "category": "task", "start": "16:00", "minutes": 30,
                                    "overlap": "leave"})
        self.assertIn("Oil the hinges has no list yet", str(r))
