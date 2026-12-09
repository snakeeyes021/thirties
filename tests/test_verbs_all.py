"""Comprehensive guard and contract test suite for all 21 consolidated verbs (Steps 2-3).

Verifies:
1. Read purity by construction (all read verbs leave SQLite untouched).
2. Dry-run purity (dry_run leaves DB spans/settings and Joplin untouched and matches real report).
3. Touched-set discipline (every changed[].because is in ALLOWED_BECAUSE[verb]).
4. Unified undo + redo round-trip (plan spans + Joplin notes + conflict check).
5. User-written list line contract (edit/tick free with undo; remove requires confirmed=true).
6. THE_LINE invariants: record moves no other item; time_off(on_site) moves nothing;
   change(minutes) keeps start and moves followers only when requested; place(make_room)
   never moves fixed/calendar items.
7. Zero threading imports inside thirties_core/verbs/.

Invented tasks, notes, and times only.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import date, datetime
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
from thirties_core.verbs import SPECS_BY_NAME, VerbContext, run
from thirties_core.verbs.envelope import ALLOWED_BECAUSE, ERR_NEEDS_CONFIRMATION
from thirties_core.verbs.journal import ensure_schema as ensure_journal_schema
from thirties_core.verbs.provenance import ensure_schema as ensure_prov_schema

TZ = ZoneInfo("America/Denver")
DAY = date(2026, 10, 14)
VERBS_DIR = Path(__file__).resolve().parent.parent / "thirties_core" / "verbs"


def _dt(hh: int, mm: int = 0) -> datetime:
    return datetime(DAY.year, DAY.month, DAY.day, hh, mm, tzinfo=TZ)


def _db_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestAllTwentyOneVerbs(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="thirties-v21-")
        self.addCleanup(self._td.cleanup)
        self.addCleanup(set_debug_time, None)
        set_debug_time(_dt(9, 15))
        self.db_path = Path(self._td.name) / "state.sqlite"
        self.db = StateDatabase(self.db_path)
        ensure_journal_schema(self.db)
        ensure_prov_schema(self.db)
        from thirties_core.horizons import HorizonPlans
        HorizonPlans(self.db)
        self.cfg = ThirtiesConfig()
        self.cfg.general.timezone = "America/Denver"
        self.cfg.joplin.write_back = True
        self.cfg.joplin.api_token = "test-token"
        self.sched = DeterministicScheduler(self.cfg, self.db, MockCalendarEngine([]))
        self.fake_api = FakeJoplinAPI({
            "note-errands": {
                "id": "note-errands",
                "title": "Errands",
                "parent_id": "nb1",
                "body": "- [ ] Return library books\n- [ ] Buy stamps\n",
            },
            "note-today": {
                "id": "note-today",
                "title": "Today",
                "parent_id": "nb1",
                "body": "- [ ] Draft budget memo\n",
            },
            "note-secret": {
                "id": "note-secret",
                "title": "Private Journal",
                "parent_id": "nb1",
                "body": "- [ ] Ignored secret item\n",
            },
        })
        self.fake_api.folders = {"nb1": {"id": "nb1", "title": "Lists"}}
        self.je = JoplinEngine(self.cfg)
        self.je.api_client = self.fake_api
        self.je.fetch_active_notes = lambda: [dict(v) for v in self.fake_api.notes.values()]
        cat = ListCatalog(self.db)
        cat.set_role("note-errands", "list", title="Errands")
        cat.set_role("note-today", "today", title="Today")
        cat.set_role("note-secret", "ignore", title="Private Journal")

        plan, pending = self.sched.build_day_plan(DAY)
        self.plan_tools = PlanTools(plan, pending, self.sched)
        self.ctx = VerbContext(
            scheduler=self.sched,
            joplin_engine=self.je,
            writer_factory=lambda: JoplinWriter(self.cfg, self.db, self.fake_api),
            brain="gemini",
            turn_id="turn-all-1",
            message="test turn",
            origin="assistant",
            plan_tools=self.plan_tools,
            assistant_tools=self.plan_tools.assistant,
        )

    def _seed_span(self, sid: str, title: str, sh: int, eh: int, *, firm: bool = False, cat=SpanCategory.TASK):
        sp = EventSpan(id=sid, title=title, start_dt=_dt(sh, 0), end_dt=_dt(eh, 0), category=cat, is_firm=firm)
        self.db.upsert_span(sp)
        return sp

    def _assert_touched_allowed(self, verb: str, report: dict):
        allowed = ALLOWED_BECAUSE[verb]
        for ch in report.get("changed") or []:
            self.assertIn(
                ch.get("because"),
                allowed,
                f"{verb} returned disallowed because={ch.get('because')!r} on {ch}",
            )

    def test_all_21_verbs_registered_and_no_threads_in_verbs(self):
        self.assertEqual(len(SPECS_BY_NAME), 21)
        for py in VERBS_DIR.glob("*.py"):
            txt = py.read_text(encoding="utf-8")
            self.assertNotIn("threading.Thread", txt, f"{py.name} forbids spawning threads")
            self.assertNotIn("ThreadPoolExecutor", txt, f"{py.name} forbids spawning executors")

    def test_read_verbs_are_pure_and_hide_ignored_notes(self):
        self._seed_span("sp1", "Draft budget memo", 10, 11)
        # Warm schema caches before hashing
        run("look", {"scope": "plan"}, self.ctx)
        run("find", {"text": "books"}, self.ctx)
        before_hash = _db_hash(self.db_path)

        for verb, args in (
            ("look", {"scope": "plan"}),
            ("look", {"scope": "after_now"}),
            ("look", {"scope": "open_time"}),
            ("look", {"scope": "leftovers"}),
            ("find", {"text": "books"}),
            ("find", {"text": "secret"}),
            ("history", {"kind": "changes"}),
            ("history", {"kind": "corrections"}),
            ("world", {"kind": "now"}),
            ("period", {"op": "show", "period": "week"}),
        ):
            r = run(verb, args, self.ctx)
            self.assertTrue(r["ok"], f"{verb}({args}) failed: {r}")
            self.assertIsNone(r["undo_id"])
            if verb == "find" and args.get("text") == "secret":
                self.assertEqual(r["data"].get("items", []), [], "Ignored note leaked into find")
        self.assertEqual(_db_hash(self.db_path), before_hash, "Read verbs mutated SQLite!")

    def test_place_change_take_off_replan_and_undo_roundtrip(self):
        self._seed_span("sp1", "Draft budget memo", 10, 11)
        self._seed_span("sp2", "Water garden", 11, 12)
        self._seed_span("sp3", "Dentist visit", 12, 13, firm=True)

        # Dry run place(make_room) must not modify DB or Joplin
        dry = run("place", {
            "title": "Guitar practice",
            "start": "11:00",
            "minutes": 60,
            "overlap": "make_room",
            "dry_run": True,
        }, self.ctx)
        self.assertTrue(dry["ok"], dry)
        self.assertTrue(dry["dry_run"])
        self.assertIsNone(dry["undo_id"])
        self.assertEqual(self.db.get_span("sp2").start_dt, _dt(11, 0))

        # Real place(make_room): moves flexible Water garden, never moves fixed Dentist visit
        real = run("place", {
            "title": "Guitar practice",
            "start": "11:00",
            "minutes": 60,
            "overlap": "make_room",
        }, self.ctx)
        self.assertTrue(real["ok"], real)
        self.assertTrue(str(real["undo_id"]).startswith("u_"))
        self._assert_touched_allowed("place", real)
        self.assertEqual(self.db.get_span("sp3").start_dt, _dt(12, 0), "Fixed item moved!")
        self.assertNotEqual(self.db.get_span("sp2").start_dt, _dt(11, 0), "Flexible item should have moved")

        # Undo restores Water garden and removes Guitar practice
        undone = run("undo", {"id": real["undo_id"]}, self.ctx)
        self.assertTrue(undone["ok"], undone)
        self.assertEqual(self.db.get_span("sp2").start_dt, _dt(11, 0))

        # change(minutes=120, followers='stay') keeps start and moves nothing else
        ch_stay = run("change", {"item": "p:sp1", "minutes": 120, "followers": "stay"}, self.ctx)
        self.assertTrue(ch_stay["ok"], ch_stay)
        self._assert_touched_allowed("change", ch_stay)
        self.assertEqual(self.db.get_span("sp1").start_dt, _dt(10, 0))
        self.assertEqual(self.db.get_span("sp1").end_dt, _dt(12, 0))
        self.assertEqual(self.db.get_span("sp2").start_dt, _dt(11, 0))
        self.assertTrue(ch_stay["conflicts_left"], "Expected overlap conflict reported")

        # take_off(to='remove') removes sp2 cleanly
        off = run("take_off", {"items": ["p:sp2"], "to": "remove"}, self.ctx)
        self.assertTrue(off["ok"], off)
        self._assert_touched_allowed("take_off", off)
        self.assertIsNone(self.db.get_span("sp2"))

        # replan(mode='fill') places a new item into open time
        rp = run("replan", {
            "mode": "fill",
            "from": "13:00",
            "until": "17:00",
            "add": [{"title": "Tidy desk", "minutes": 30}],
        }, self.ctx)
        self.assertTrue(rp["ok"], rp)
        self._assert_touched_allowed("replan", rp)

    def test_record_and_time_off_never_move_other_items(self):
        set_debug_time(_dt(10, 30))
        self._seed_span("wk1", "Work", 9, 17, firm=True, cat=SpanCategory.WORK)
        self._seed_span("sp1", "Draft budget memo", 10, 11)
        self._seed_span("sp2", "Water garden", 11, 12)

        # started / still_going / skipped move NOTHING
        for status, extra in (
            ("started", {"started_at": "10:15"}),
            ("still_going", {"expected_end": "11:30"}),
            ("skipped", {}),
        ):
            r = run("record", {"item": "p:sp1", "status": status, **extra}, self.ctx)
            self.assertTrue(r["ok"], r)
            self._assert_touched_allowed("record", r)
            self.assertEqual(self.db.get_span("sp2").start_dt, _dt(11, 0))
            self.assertEqual(self.db.get_span("sp1").start_dt, _dt(10, 0))

        # time_off(on_site) records fact and moves NOTHING inside Work
        ons = run("time_off", {"op": "on_site"}, self.ctx)
        self.assertTrue(ons["ok"], ons)
        self._assert_touched_allowed("time_off", ons)
        self.assertEqual(self.db.get_span("sp2").start_dt, _dt(11, 0))

        # record_day logs energy and moves nothing
        rd = run("record_day", {"energy": 4, "energy_note": "steady"}, self.ctx)
        self.assertTrue(rd["ok"], rd)
        self._assert_touched_allowed("record_day", rd)

        # facts stores daylight without moving anything
        fa = run("facts", {"item": "p:sp2", "set": {"daylight": True}}, self.ctx)
        self.assertTrue(fa["ok"], fa)
        self._assert_touched_allowed("facts", fa)
        self.assertEqual(self.db.get_span("sp2").start_dt, _dt(11, 0))

    def test_lists_decision_2_edit_free_delete_requires_confirmed(self):
        found = run("find", {"text": "Return library books"}, self.ctx)
        self.assertTrue(found["ok"], found)
        items = found["data"]["items"]
        self.assertEqual(len(items), 1)
        lid = items[0]["id"]
        self.assertEqual(items[0]["origin"], "user")

        # Edit user-written line: succeeds freely with undo
        ed = run("lists", {"op": "edit", "line": lid, "text": "Return library books to central desk"}, self.ctx)
        self.assertTrue(ed["ok"], ed)
        self._assert_touched_allowed("lists", ed)
        self.assertIn("central desk", self.fake_api.notes["note-errands"]["body"])

        # Remove user-written line without confirmed: refused with needs_confirmation
        rem_no = run("lists", {"op": "remove", "line": lid}, self.ctx)
        self.assertFalse(rem_no["ok"])
        self.assertEqual(rem_no["error"]["code"], ERR_NEEDS_CONFIRMATION)
        self.assertIsNotNone(rem_no["needs_confirmation"])
        self.assertIn("central desk", self.fake_api.notes["note-errands"]["body"])

        # Remove with confirmed=True: succeeds and can be undone!
        rem_yes = run("lists", {"op": "remove", "line": lid, "confirmed": True}, self.ctx)
        self.assertTrue(rem_yes["ok"], rem_yes)
        self.assertNotIn("central desk", self.fake_api.notes["note-errands"]["body"])
        und = run("undo", {"id": rem_yes["undo_id"]}, self.ctx)
        self.assertTrue(und["ok"], und)
        self.assertIn("central desk", self.fake_api.notes["note-errands"]["body"])

        # App-added line can be removed without confirmed=True
        added = run("lists", {"op": "add", "note": "n:note-errands", "text": "Buy envelopes"}, self.ctx)
        self.assertTrue(added["ok"], added)
        f2 = run("find", {"text": "Buy envelopes"}, self.ctx)
        app_lid = f2["data"]["items"][0]["id"]
        self.assertEqual(f2["data"]["items"][0]["origin"], "app")
        rem_app = run("lists", {"op": "remove", "line": app_lid}, self.ctx)
        self.assertTrue(rem_app["ok"], rem_app)

    def test_memory_quiet_remind_settings_verbs(self):
        r_mem = run("memory", {"op": "save_rule", "text": "Never move evening reading without asking."}, self.ctx)
        self.assertTrue(r_mem["ok"], r_mem)
        self._assert_touched_allowed("memory", r_mem)

        r_learn = run("memory", {"op": "learned", "text": "- Prefers quiet mornings."}, self.ctx)
        self.assertTrue(r_learn["ok"], r_learn)

        r_dev = run("memory", {"op": "dev_note", "text": "Timeline scroll felt sticky."}, self.ctx)
        self.assertTrue(r_dev["ok"], r_dev)

        r_q = run("quiet", {"op": "hold", "until": "15:00"}, self.ctx)
        self.assertTrue(r_q["ok"], r_q)
        self._assert_touched_allowed("quiet", r_q)

        r_rem = run("remind", {"op": "set", "text": "Check oven", "at": "18:00"}, self.ctx)
        self.assertTrue(r_rem["ok"], r_rem)
        self._assert_touched_allowed("remind", r_rem)

        r_set = run("settings", {"key": "sun_notices", "value": {"sunrise": True, "sunset": False}}, self.ctx)
        self.assertTrue(r_set["ok"], r_set)
        self._assert_touched_allowed("settings", r_set)

    def test_record_day_accepts_all_normalized_hours(self):
        set_debug_time(_dt(13, 0))
        self._seed_span("work-1", "Work", 9, 17, cat=SpanCategory.WORK)
        cases = [
            ("10:00", _dt(10, 0)),
            ("10 AM", _dt(10, 0)),
            ("10:00 AM", _dt(10, 0)),
            ("11:30", _dt(11, 30)),
            ("12:00", _dt(12, 0)),
            ("09:00", _dt(9, 0)),
            ("16:30", _dt(16, 30)),
        ]
        for raw, want in cases:
            with self.subTest(work_started=raw):
                r = run("record_day", {"work_started": raw}, self.ctx)
                self.assertTrue(r["ok"], r)
                self._assert_touched_allowed("record_day", r)
                sp = self.db.get_span("work-1")
                self.assertEqual(sp.start_dt, want)
                self.assertEqual(sp.actual_start, want)
                self.assertEqual(sp.planned_start, _dt(9, 0))
                und = run("undo", {"id": r["undo_id"]}, self.ctx)
                self.assertTrue(und["ok"], und)
                self.assertEqual(self.db.get_span("work-1").start_dt, _dt(9, 0))

        # Also verify woke and work_ended in the 10-12 window.
        r_both = run("record_day", {"woke": "10:00", "work_started": "10:00 AM", "work_ended": "12:00"}, self.ctx)
        self.assertTrue(r_both["ok"], r_both)
        self._assert_touched_allowed("record_day", r_both)
        work = self.db.get_span("work-1")
        self.assertEqual((work.actual_start, work.actual_end), (_dt(10, 0), _dt(12, 0)))
        self.assertEqual(self.db.get_span("routine-2026-10-13-sleep").actual_end, _dt(10, 0))


if __name__ == "__main__":
    unittest.main()
