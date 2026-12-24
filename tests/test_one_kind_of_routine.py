"""Anything that repeats is one kind of thing, with three settings: how often, when (and how fixed that is), and its
steps, if it has any. Every setting works the same with steps and without; only steps need a note. Daily anchors
stored before that become routines without steps, with nothing lost, and devices on both versions can still sync."""

import json
import multiprocessing
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from tests.fixtures import DAY, at, line_with, make_scheduler
from tests.test_routines import TOMORROW, RoutineCase
from thirties_core.astronomy import set_debug_time
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.plan_tools import NOT_DONE, PlanTools
from thirties_core.routines import RoutineBook, is_due, last_done_on, note_of, own_id, own_routine
from thirties_core.scheduler import StateDatabase
from thirties_core.week import DAYS
from thirties_core.verbs import run
from thirties_core.verbs.scope import VerbScope

CADENCES = (("every day", {"every": "day"}), ("every other day", {"every": "days", "n": 2}),
            ("Thu and Sat", {"every": "weekdays", "days": ["thu", "sat"]}), ("on request", {"every": "asked"}))


class OneKindCase(RoutineCase):

    def verb(self, args, tools=None, ok=True):
        r = run("routine", args, (tools or self.t).assistant.routines._verb_context())
        self.assertEqual(r["ok"], ok, r)
        return r

    def book(self):
        return RoutineBook(self.sched.state_db)

    def stored(self, title):
        return self.book().get(own_id(title))

    def facts(self, tools=None):
        t = tools or self.t
        return t.assistant.routines.due_setup_facts(t.day_plan, t._now())

    def fixed_on_plan(self, tools, title):
        return tools._is_fixed(next(s for s in tools.day_plan.spans if s.title == title))


class TestSettings(OneKindCase):

    def test_one_call_says_how_often_and_what_it_follows_with_no_note(self):
        self.verb({"op": "set", "name": "Lunch", "repeat": "every day", "at": "12:00", "minutes": 30})
        notes = set(self.api.notes)
        self.verb({"op": "set", "name": "Stretch", "repeat": "every other day", "after": "Lunch", "minutes": 15})
        r = self.stored("Stretch")
        self.assertEqual((r.repeat, r.at, r.parts[0]["after"], r.minutes, r.fixed),
                         ({"every": "days", "n": 2}, "12:30", "Lunch", 15, False))
        self.assertEqual(set(self.api.notes), notes)
        self.assertFalse(self.spans(self.t, "Stretch"))  # stored only
        line_with(self.facts(), "Stretch", "every other day", "right after Lunch", "12:30 PM", "15m")

    def test_every_cadence_with_steps_and_without(self):
        self.t.execute("set_routine", {"routine": "Studio opening", "parts": [{"start": "9:00 AM", "items": ["Shower"]}]})
        for words, want in CADENCES:
            with self.subTest(words):
                self.verb({"op": "set", "name": "Watercolor hour", "repeat": words, "at": "16:00"})
                self.verb({"op": "set", "name": "Studio opening", "repeat": words})
                own, steps = self.stored("Watercolor hour"), self.book().get("n_routine", "Studio opening")
                self.assertEqual(own.repeat, want)
                self.assertEqual(steps.repeat, want)
                for k in range(4):  # the same days, whichever it is
                    d = DAY + timedelta(days=k)
                    gen = self.sched.config.general
                    self.assertEqual(is_due(own, d, gen, DAY), is_due(steps, d, gen, DAY), d)
                facts = self.facts()
                for title in ("Watercolor hour", "Studio opening"):
                    (self.assertNotIn if want["every"] == "asked" else self.assertIn)(title, facts)

    def test_fixed_or_not_with_steps_and_without(self):
        self.t.execute("set_routine", {"routine": "Studio opening", "parts": [{"start": "9:00 AM", "items": ["Shower"]}]})
        for fixed in (True, False):
            with self.subTest(fixed=fixed):
                self.verb({"op": "set", "name": "Fish food", "at": "17:00", "fixed": fixed})
                self.verb({"op": "set", "name": "Studio opening", "fixed": fixed})
                (self.assertIn if fixed else self.assertNotIn)("fixed", self.facts())
                self.verb({"op": "place", "name": "Fish food"})
                self.verb({"op": "place", "name": "Studio opening", "parts": [{"start": "09:00", "steps": ["Shower"]}]})
                t = self.tools_for(DAY)
                self.assertEqual(self.fixed_on_plan(t, "Fish food"), fixed)
                self.assertEqual(self.fixed_on_plan(t, "Shower"), fixed)

    def test_a_fixed_time_isnt_learned_away(self):
        self.t.execute("put_routine", {"routine": "Studio opening", "parts": [{"start": "9:00 AM", "items": ["Shower"]}]})
        self.t.execute("set_routine", {"routine": "Studio opening", "fixed": True})
        self.t.execute("put_routine", {"routine": "Studio opening", "parts": [{"start": "8:30 PM", "items": ["Shower"]}]})
        self.assertEqual(self.book().get("n_routine").at, "09:00")

    def test_one_setting_leaves_the_others(self):
        self.verb({"op": "set", "name": "Fish food", "repeat": "every 3 days", "at": "17:15", "minutes": 10, "fixed": True})
        self.verb({"op": "set", "name": "Fish food", "at": "18:15"})
        r = self.stored("Fish food")
        self.assertEqual((r.repeat, r.at, r.minutes, r.fixed), ({"every": "days", "n": 3}, "18:15", 10, True))

    def test_a_name_that_isnt_a_routine(self):
        r = self.verb({"op": "set", "name": "Kite repair", "last_done": "2026-10-12"}, ok=False)
        self.assertIn("Studio opening", json.dumps(r))  # what there is, to pick from
        self.verb({"op": "set", "name": "Kite repair", "repeat": "on request"})
        self.assertEqual(self.stored("Kite repair").parts, [])  # no time asked for: it's never due by itself
        r = self.verb({"op": "set", "name": "Kite repair", "parts": [{"start": "09:00", "steps": ["Sand", "Glue"]}]},
                      ok=False)
        self.assertIn("note", json.dumps(r))  # steps need one

    def test_no_time_given_and_none_known(self):
        self.verb({"op": "set", "name": "Stretch", "after": "Supper club", "repeat": "every day"}, ok=False)
        self.verb({"op": "set", "name": "Stretch", "after": "Supper club", "at": "20:00"})
        self.assertEqual(self.stored("Stretch").at, "20:00")
        self.verb({"op": "set", "name": "Stretch", "after": "Stretch"}, ok=False)
        self.verb({"op": "set", "name": "Sketch", "repeat": "every other day"})
        line_with(self.facts(), "Sketch", "every other day", "no usual time yet")

    def test_the_older_names_still_work(self):
        self.verb({"op": "anchor", "name": "Dinner", "anchor": {"at": "18:00", "minutes": 60, "days": ["sat", "sun"]}})
        r = self.stored("Dinner")
        self.assertEqual((r.repeat, r.at, r.minutes), ({"every": "weekdays", "days": ["sat", "sun"]}, "18:00", 60))
        self.verb({"op": "anchor", "name": "Dinner", "anchor": {"action": "edit", "at": "19:00"}})
        self.assertEqual(self.stored("Dinner").repeat, r.repeat)
        self.verb({"op": "anchor", "name": "Dinner", "anchor": {"action": "remove"}})
        self.assertEqual(self.book().own(), [])
        self.verb({"op": "anchor", "name": "Dinner", "anchor": {"action": "remove"}}, ok=False)

    def test_the_chat_tool_makes_and_changes_one(self):
        self.t.execute("set_anchor", {"title": "Lunch", "time": "12:00 PM"})
        out = self.t.execute("set_routine", {"routine": "Stretch", "repeat": "every other day", "after": "Lunch",
                                             "duration": "15 minutes"})
        self.assertFalse(out.startswith(NOT_DONE), out)
        line_with(out, "Stretch", "after Lunch", "15m", "every other day", "Thu Oct 15")
        self.t.execute("set_routine", {"routine": "Stretch", "time": "3:00 PM"})
        self.assertEqual(self.stored("Stretch").parts, [{"items": ["Stretch"], "at": "15:00", "fallback": ""}])
        self.assertIn("won't go on", self.t.execute("set_routine", {"routine": "Stretch", "remove": True}))
        self.assertNotIn("Stretch", self.facts())
        self.assertTrue(self.t.execute("set_routine", {"routine": "Deep Clean", "remove": True}).startswith(NOT_DONE))


class TestOnTheDay(OneKindCase):

    def setUp(self):
        super().setUp()
        self.verb({"op": "set", "name": "Lunch", "at": "12:00"})
        self.verb({"op": "set", "name": "Stretch", "repeat": "every other day", "after": "Lunch", "minutes": 15})

    def test_after_something_follows_it_on_the_plan(self):
        self.verb({"op": "place", "name": "Lunch", "at": "13:00"})
        t = self.tools_for(DAY)
        line_with(self.facts(t), "Stretch", "right after Lunch", "1:30 PM")
        self.verb({"op": "place", "name": "Stretch"}, t)
        span = self.spans(self.tools_for(DAY), "Stretch")[0]
        self.assertEqual((span.start_dt, span.duration_minutes), (at("13:30"), 15))

    def test_placing_it_again_moves_it(self):
        self.verb({"op": "place", "name": "Stretch", "at": "14:00"})
        self.verb({"op": "place", "name": "Stretch", "at": "16:00"})
        self.assertEqual([s.start_dt for s in self.spans(self.tools_for(DAY), "Stretch")], [at("16:00")])
        self.assertEqual(self.body("n_today").count("Stretch"), 1)
        self.t.execute("put_routine", {"routine": "Stretch", "start": "5:00 PM"})
        self.assertEqual([s.start_dt for s in self.spans(self.tools_for(DAY), "Stretch")], [at("17:00")])

    def test_every_other_day_counts_from_when_it_was_done(self):
        self.verb({"op": "place", "name": "Stretch"})
        t = self.tools_for(DAY)
        t.execute("log_outcome", {"event": self.spans(t, "Stretch")[0].id, "status": "done"})
        self.assertEqual(self.spans(self.tools_for(DAY), "Stretch")[0].status, SpanStatus.DONE)
        for k, due in ((1, False), (2, True)):
            set_debug_time(at("08:00", k))
            facts = self.facts(self.tools_for(DAY + timedelta(days=k)))
            (self.assertIn if due else self.assertNotIn)("Stretch", facts)
            self.assertIn("Lunch", facts)

    def test_done_before_sunrise_counts_for_that_morning(self):
        """6:30 on a December morning is before sunrise (7:06), and still that day's."""
        self.verb({"op": "set", "name": "Stretch", "repeat": "every other day", "at": "06:30"})
        start = at("06:30", (date(2026, 12, 15) - DAY).days)
        span = EventSpan(id="early", title="Stretch", start_dt=start, end_dt=start + timedelta(minutes=30),
                         category=SpanCategory.TASK, status=SpanStatus.DONE)
        self.sched.state_db.upsert_span(span)
        r, gen = self.stored("Stretch"), self.sched.config.general
        done = last_done_on(self.sched.state_db, note_of(r), r, gen)
        self.assertEqual(done, date(2026, 12, 15))
        self.assertFalse(is_due(r, date(2026, 12, 16), gen, done))

    def test_the_offline_morning_places_both(self):
        out = self.t.assistant.routines.set_up_current()
        line_with(out, "Lunch", "12:00 PM", "Stretch", "12:30 PM")
        self.assertEqual(self.spans(self.t, "Stretch")[0].start_dt, at("12:30"))

    def test_skipping_one_without_steps(self):
        self.verb({"op": "place", "name": "Stretch"})
        self.verb({"op": "skip", "name": "Stretch", "skip": "this_time"})
        self.assertEqual(self.spans(self.tools_for(DAY), "Stretch")[0].status, SpanStatus.SKIPPED)
        self.assertNotIn("Stretch", self.facts())
        set_debug_time(at("08:00", 1))
        self.assertNotIn("Stretch", self.facts(self.tools_for(TOMORROW)))  # a full cycle later
        set_debug_time(at("08:00", 2))
        t = self.tools_for(DAY + timedelta(days=2))
        self.assertIn("Stretch", self.facts(t))
        out = t.execute("skip_routine", {"routine": "Lunch", "how": "until", "until": "Oct 20"})
        self.assertIn("Next: Tue Oct 20", out)
        self.assertNotIn("Lunch (", self.facts(t))

    def test_listing_shows_every_routine_and_changes_nothing(self):
        before = self.book().all_records()
        r = self.verb({"op": "list"})
        rows = {x["name"]: x for x in r["data"]["routines"]}
        self.assertEqual(set(rows), {"Studio opening", "Deep Clean", "Lunch", "Stretch"})
        self.assertEqual((rows["Stretch"]["repeat"], rows["Stretch"]["usual"], rows["Stretch"]["minutes"]),
                         ("every other day", [{"at": "after Lunch", "start": "12:30"}], 15))
        self.assertIn("Shower", rows["Studio opening"]["steps"])
        self.assertEqual(self.book().all_records(), before)

    def test_undo_takes_a_new_one_back(self):
        r = self.verb({"op": "set", "name": "Sketch", "repeat": "Mon and Thu", "at": "10:00"})
        self.assertEqual([(c["kind"], c["title"]) for c in r["changed"]], [("routine", "Sketch")])
        self.assertTrue(run("undo", {"id": r["undo_id"]}, self.t.assistant.routines._verb_context())["ok"])
        self.assertEqual([x.title for x in self.book().own()], ["Lunch", "Stretch"])


OLD_TABLES = """
CREATE TABLE routine_plans (
    note_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', repeat TEXT NOT NULL DEFAULT '',
    parts TEXT NOT NULL DEFAULT '[]', placement_source TEXT NOT NULL DEFAULT '', last_done TEXT NOT NULL DEFAULT '',
    skipped_on TEXT NOT NULL DEFAULT '', snoozed_until TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);
CREATE TABLE daily_anchors (
    key TEXT PRIMARY KEY, title TEXT NOT NULL, at TEXT NOT NULL, minutes INTEGER NOT NULL DEFAULT 30,
    fixed INTEGER NOT NULL DEFAULT 0, days TEXT NOT NULL DEFAULT '[]', removed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL);
"""
THEN = "2026-10-01T08:00:00+00:00"
LATER = "2026-10-02T08:00:00+00:00"
PARTS = [{"items": ["Sweep the kiln", "Mix the glaze"], "at": "09:30", "fallback": "after work"}]


class TestWhatWasStoredBefore(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.sqlite"
        self.old = sqlite3.connect(self.path)
        self.addCleanup(self.old.close)
        self.old.executescript(OLD_TABLES)
        self.old.execute("INSERT INTO routine_plans VALUES (?,?,?,?,?,?,?,?,?)",
                         ("n_kiln", "Kiln room", '{"every": "days", "n": 3}', json.dumps(PARTS), "user", "2026-09-30",
                          "2026-09-27", "2026-10-03", THEN))
        self.old.executemany("INSERT INTO daily_anchors VALUES (?,?,?,?,?,?,?,?)", [
            ("supper", "Supper", "18:40", 55, 0, "[]", 0, THEN),
            ("feed the newt", "Feed the newt", "17:05", 5, 1, '["mon", "fri"]', 0, THEN),
            ("tea break", "Tea break", "10:50", 30, 0, "[]", 1, THEN)])
        self.old.commit()

    def book(self):
        return RoutineBook(StateDatabase(self.path))

    def test_everything_comes_along(self):
        book = self.book()
        kiln = book.get("n_kiln")
        self.assertEqual((kiln.title, kiln.repeat, kiln.parts, kiln.placement_source, kiln.last_done, kiln.skipped_on,
                          kiln.snoozed_until, kiln.updated_at, kiln.fixed),
                         ("Kiln room", {"every": "days", "n": 3}, PARTS, "user", "2026-09-30", "2026-09-27",
                          "2026-10-03", THEN, False))
        self.assertEqual([(r.title, r.at, r.minutes, r.fixed, r.repeat, r.removed, r.updated_at)
                          for r in book.own(include_removed=True)],
                         [("Tea break", "10:50", 30, False, {"every": "day"}, True, THEN),
                          ("Feed the newt", "17:05", 5, True, {"every": "weekdays", "days": ["mon", "fri"]}, False, THEN),
                          ("Supper", "18:40", 55, False, {"every": "day"}, False, THEN)])
        self.assertEqual([r.title for r in book.own()], ["Feed the newt", "Supper"])
        self.assertEqual(self.old.execute("SELECT count(*) FROM daily_anchors").fetchone()[0], 3)  # left as it was

    def test_opening_again_keeps_what_changed_since(self):
        book = self.book()
        r = book.get(own_id("Supper"))
        r.repeat, r.minutes = {"every": "days", "n": 2}, 40
        book.save(r)
        again = self.book().get(own_id("Supper"))
        self.assertEqual((again.repeat, again.minutes), ({"every": "days", "n": 2}, 40))
        self.assertEqual(len(self.book().own(include_removed=True)), 3)

    def test_what_an_older_version_changed_since_comes_in(self):
        self.book()
        self.old.execute("UPDATE daily_anchors SET at = '19:10', updated_at = ? WHERE key = 'supper'", (LATER,))
        self.old.commit()
        self.assertEqual(self.book().get(own_id("Supper")).at, "19:10")

    def test_a_new_database_needs_no_old_table(self):
        db = StateDatabase(self.path.with_name("new.sqlite"))
        self.assertEqual(RoutineBook(db).own(), [])


def open_in_step(paths, barrier, errors):
    """One program opening each database at the same moment as the others."""
    for path in paths:
        barrier.wait(30)
        try:
            StateDatabase(Path(path))
        except Exception as e:
            errors.put(f"{type(e).__name__}: {e}")


class TestOpeningAnOlderDatabase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def old_db(self, name="state.sqlite", anchors=()):
        path = self.dir / name
        conn = sqlite3.connect(path)
        conn.executescript(OLD_TABLES)
        conn.execute("INSERT INTO routine_plans VALUES (?,?,?,?,?,?,?,?,?)",
                     ("n_kiln", "Kiln room", "", json.dumps(PARTS), "user", "", "", "", THEN))
        conn.executemany("INSERT INTO daily_anchors VALUES (?,?,?,?,?,?,?,?)",
                         anchors or [("supper", "Supper", "18:40", 55, 1, "[]", 0, THEN)])
        conn.commit()
        conn.close()
        return path

    def columns(self, path):
        conn = sqlite3.connect(path)
        try:
            return [r[1] for r in conn.execute("PRAGMA table_info(routine_plans)")]
        finally:
            conn.close()

    def test_several_programs_opening_at_once(self):
        paths = [str(self.old_db(f"{i}.sqlite")) for i in range(15)]
        ctx = multiprocessing.get_context("spawn")
        barrier, errors = ctx.Barrier(4), ctx.Queue()
        procs = [ctx.Process(target=open_in_step, args=(paths, barrier, errors)) for _ in range(4)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(120)
        found = []
        while not errors.empty():
            found.append(errors.get())
        self.assertEqual((found, [p.exitcode for p in procs]), ([], [0] * 4))
        for path in paths:
            book = RoutineBook(StateDatabase(Path(path)))
            self.assertEqual([(r.title, r.minutes, r.fixed) for r in book.own()], [("Supper", 55, True)])
            self.assertEqual(book.get("n_kiln").parts, PARTS)
            self.assertEqual(len(self.columns(path + ".pre-t9.bak")), 9)

    def test_a_copy_is_kept_from_before_the_first_change_only(self):
        path = self.old_db()
        backup = path.with_name("state.sqlite.pre-t9.bak")
        StateDatabase(path)
        self.assertEqual(len(self.columns(backup)), 9)
        conn = sqlite3.connect(backup)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT key, at, minutes FROM daily_anchors").fetchall(), [("supper", "18:40", 55)])
        before = backup.read_bytes()
        book = RoutineBook(StateDatabase(path))
        book.save(own_routine("Bath", "20:00"))
        StateDatabase(path)
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["state.sqlite", "state.sqlite.pre-t9.bak"])

    def test_a_new_database_gets_no_copy(self):
        path = self.dir / "new.sqlite"
        RoutineBook(StateDatabase(path))
        RoutineBook(StateDatabase(path))
        self.assertEqual([p.name for p in self.dir.iterdir()], ["new.sqlite"])

    def test_opening_inside_a_read_leaves_it_alone(self):
        path = self.old_db()
        db = StateDatabase.__new__(StateDatabase)
        db.db_path = path
        with VerbScope(path, is_write=False, now=at("08:00")):
            self.assertEqual(RoutineBook(db).get("n_kiln").title, "Kiln room")
        self.assertEqual(len(self.columns(path)), 9)

    def test_odd_stored_values(self):
        path = self.old_db(anchors=[("garden", "Garden", "07:40", 0, 0, "[mon", 0, ""),
                                    ("piano", "Piano", "16:20", 20, 0, json.dumps(list(reversed(DAYS))), 0, THEN),
                                    ("plants", "Plants", "08:10", 10, 0, "7", 0, THEN)])
        sched = make_scheduler(db_path=path)
        book = RoutineBook(sched.state_db)
        got = {r.title: (r.repeat, r.minutes) for r in book.own()}
        self.assertEqual(got, {"Garden": ({"every": "day"}, 30), "Piano": ({"every": "day"}, 20),
                               "Plants": ({"every": "day"}, 10)})
        self.assertTrue(book.get(own_id("Garden")).updated_at)

    def test_one_stored_with_no_time_of_change_can_be_removed(self):
        path = self.old_db(anchors=[("garden", "Garden", "07:40", 15, 0, "[]", 0, "")])
        sched = make_scheduler(db_path=path)
        plan, pending = sched.build_day_plan(DAY)
        out = PlanTools(plan, pending, sched).execute("set_anchor", {"title": "Garden", "remove": True})
        self.assertFalse(out.startswith(NOT_DONE), out)
        self.assertEqual(RoutineBook(sched.state_db).own(), [])


class TestSyncWithAnOlderVersion(unittest.TestCase):

    def setUp(self):
        self.a, self.b = RoutineBook(make_scheduler().state_db), RoutineBook(make_scheduler().state_db)

    def send(self, one, other, records=None):
        return [other.merge_record(r) for r in (one.all_records() if records is None else records)]

    def test_between_new_versions_everything_travels(self):
        self.a.save(own_routine("Lunch", "12:00"))
        self.a.save(own_routine("Stretch", "12:30", 15, True, {"every": "days", "n": 2}, after="Lunch"))
        self.a.save(own_routine("Bath", repeat={"every": "asked"}))
        self.send(self.a, self.b)
        self.assertEqual(self.b.own(), self.a.own())
        self.assertFalse(any(self.send(self.a, self.b)))  # nothing newer
        r = self.a.get(own_id("Stretch"))
        r.removed = True
        self.a.save(r)
        self.send(self.a, self.b)
        self.assertEqual([x.title for x in self.b.own()], ["Lunch", "Bath"])

    def test_what_an_older_version_reads(self):
        """It knows kind "anchor" with days, and puts every one that isn't removed on: one it can't follow is sent
        as removed, so it never lands there every day."""
        self.a.save(own_routine("Lunch", "12:00", repeat={"every": "weekdays", "days": ["mon"]}))
        self.a.save(own_routine("Stretch", "12:30", repeat={"every": "days", "n": 2}))
        old = {r["key"]: r for r in self.a.all_records() if r["kind"] == "anchor"}
        self.assertEqual((old["lunch"]["at"], json.loads(old["lunch"]["days"]), old["lunch"]["removed"]),
                         ("12:00", ["mon"], 0))
        self.assertEqual(old["stretch"]["removed"], 1)

    def test_what_an_older_version_sends_back(self):
        self.a.save(own_routine("Stretch", "12:30", 15, repeat={"every": "days", "n": 2}))
        kept = ("key", "title", "at", "minutes", "fixed", "days", "removed", "updated_at", "kind")
        back = [{k: r[k] for k in kept} for r in self.a.all_records() if r["kind"] == "anchor"]
        self.assertFalse(any(self.send(None, self.a, back)))
        self.assertEqual(self.a.own()[0].repeat, {"every": "days", "n": 2})
        # changed there since: that wins, and what it doesn't know about stays
        r = self.a.get(own_id("Stretch"))
        r.last_done = "2026-10-12"
        self.a.save(r)
        changed = {**back[0], "removed": 0, "at": "14:00", "updated_at": "2999-01-01T00:00:00+00:00"}
        self.assertTrue(self.a.merge_record(changed))
        r = self.a.get(own_id("Stretch"))
        self.assertEqual((r.at, r.repeat, r.last_done), ("14:00", {"every": "day"}, "2026-10-12"))


    def test_passing_through_an_older_version_keeps_length_and_fixed(self):
        """The older version has no columns for how long or how fixed a routine is, and sends it back without them."""
        for minutes, fixed in ((15, True), (45, False)):
            with self.subTest(minutes=minutes):
                self.a.save(own_routine("Water the ferns", "12:30", minutes, fixed, {"every": "days", "n": 2}))
                records = self.a.all_records()
                older = [{k: v for k, v in r.items() if k not in ("minutes", "fixed", "removed")}
                         if r["kind"] == "routine" else r for r in records]
                c = RoutineBook(make_scheduler().state_db)
                for other in (c, self.a):
                    self.send(None, other, older)
                    r = other.get(own_id("Water the ferns"))
                    self.assertEqual((r.minutes, r.fixed, r.removed, r.repeat),
                                     (minutes, fixed, False, {"every": "days", "n": 2}))
                self.assertFalse(any(self.send(None, c, older)))


if __name__ == "__main__":
    unittest.main()
