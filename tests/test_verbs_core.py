"""Unit tests for Step 2 (VerbScope, TEMP-trigger capture, dry_run purity, undo journal,
line provenance, correction detection) and Step 3 guard tests.

Invented tasks, notes, and times only.
"""

from __future__ import annotations

import hashlib
import json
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
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.scheduler import DeterministicScheduler, StateDatabase
from thirties_core.verbs import VerbContext, run
from thirties_core.verbs.envelope import ALLOWED_BECAUSE, ERR_CHANGED_SINCE
from thirties_core.verbs.journal import (
    ensure_schema as ensure_journal_schema,
    format_corrections_for_context,
    inverse_line_patch,
    recent_corrections,
)
from thirties_core.verbs.provenance import (
    ensure_schema as ensure_prov_schema,
    is_app_written,
    mark_app_written,
    origin_of,
)
from thirties_core.verbs.scope import VerbScope

TZ = ZoneInfo("America/Denver")
DAY = date(2026, 10, 14)


def _dt(hh: int, mm: int = 0) -> datetime:
    return datetime(DAY.year, DAY.month, DAY.day, hh, mm, tzinfo=TZ)


def _db_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class VerbStep2Harness(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="thirties-v2-")
        self.addCleanup(self._td.cleanup)
        self.addCleanup(set_debug_time, None)
        set_debug_time(_dt(9, 15))
        self.db_path = Path(self._td.name) / "state.sqlite"
        self.db = StateDatabase(self.db_path)
        self.cfg = ThirtiesConfig()
        self.cfg.general.timezone = "America/Denver"
        self.cfg.joplin.allow_write = True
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
        })
        self.je = JoplinEngine(self.cfg)
        self.je.api_client = self.fake_api
        self.je.fetch_active_notes = lambda: [dict(v) for v in self.fake_api.notes.values()]
        self.ctx = VerbContext(
            scheduler=self.sched,
            joplin_engine=self.je,
            writer_factory=lambda: JoplinWriter(self.cfg, self.db, self.fake_api),
            brain="gemini",
            turn_id="turn-1",
            message="test turn",
            origin="assistant",
        )

    def _seed_span(self, sid: str, title: str, sh: int, eh: int, firm: bool = False) -> EventSpan:
        sp = EventSpan(
            id=sid,
            title=title,
            start_dt=_dt(sh, 0),
            end_dt=_dt(eh, 0),
            category=SpanCategory.TASK,
            is_firm=firm,
        )
        self.db.upsert_span(sp)
        return sp

    def test_scope_capture_and_dry_run_rollback_purity(self):
        ensure_journal_schema(self.db)
        ensure_prov_schema(self.db)
        self._seed_span("sp1", "Draft budget memo", 10, 11)
        before_hash = _db_hash(self.db_path)

        with VerbScope(self.db_path, is_write=True, dry_run=True, now=_dt(9, 15), db=self.db) as scope:
            sp = self.db.get_span("sp1")
            sp.end_dt = _dt(12, 0)
            self.db.upsert_span(sp)
            # Executescript DDL inside scope must not break rollback!
            with self.db._get_connection() as conn:
                conn.executescript("CREATE TABLE IF NOT EXISTS _test_ddl_only (k TEXT PRIMARY KEY);")
                conn.commit()
            captured = scope.captured_rows()
            self.assertTrue(any(r["tbl"] == "spans" for r in captured))
            scope.commit()  # dry_run=True forces rollback!

        # DB must be unchanged after dry_run rollback (span still ends at 11:00)
        sp_after = self.db.get_span("sp1")
        self.assertEqual(sp_after.end_dt, _dt(11, 0))

    def test_read_scope_always_rolls_back(self):
        self._seed_span("sp1", "Draft budget memo", 10, 11)
        with VerbScope(self.db_path, is_write=False, dry_run=False, now=_dt(9, 15), db=self.db) as scope:
            sp = self.db.get_span("sp1")
            sp.title = "Mutated during read"
            self.db.upsert_span(sp)
            scope.rollback()
        self.assertEqual(self.db.get_span("sp1").title, "Draft budget memo")

    def test_provenance_app_vs_user_and_reword_flip(self):
        ensure_prov_schema(self.db)
        self.assertEqual(origin_of(self.db, "aaaaaaaaaaaaaaaa", "note-errands", "- [ ] Return library books"), "user")
        mark_app_written(self.db, "bbbbbbbbbbbbbbbb", "note-errands", "- [ ] Buy stamps", undo_id="u_0123456789")
        self.assertTrue(is_app_written(self.db, "bbbbbbbbbbbbbbbb", "note-errands", "- [ ] Buy stamps"))
        # If the user rewords an app line, it becomes user-written
        self.assertEqual(origin_of(self.db, "bbbbbbbbbbbbbbbb", "note-errands", "- [ ] Buy postage stamps"), "user")

    def test_inverse_line_patch_recovers_after_unrelated_note_edit(self):
        before = "- [ ] Alpha\n- [ ] Beta\n- [ ] Gamma\n"
        after = "- [ ] Alpha\n- [x] Beta\n- [ ] Gamma\n"
        # Meanwhile user added a new line at the bottom (whole-note revert would fail)
        current = "- [ ] Alpha\n- [x] Beta\n- [ ] Gamma\n- [ ] Delta\n"
        patched = inverse_line_patch(before, after, current)
        self.assertEqual(patched, "- [ ] Alpha\n- [ ] Beta\n- [ ] Gamma\n- [ ] Delta\n")

        # If the edited line itself was modified again, patch refuses (returns None)
        conflicted = "- [ ] Alpha\n- [x] Beta rewritten\n- [ ] Gamma\n"
        self.assertIsNone(inverse_line_patch(before, after, conflicted))

    def test_correction_detection_on_day_page_revert(self):
        from thirties_core.plan_log import caused_by
        from thirties_core.verbs.journal import record_verb_call

        ensure_journal_schema(self.db)
        sp = self._seed_span("sp2", "Water garden", 14, 15)
        # Simulate an assistant verb moving Water garden from 14:00 to 16:00
        with self.db._get_connection() as conn:
            record_verb_call(
                conn,
                undo_id="u_aaaaaaaaaa",
                at_iso=_dt(9, 20).isoformat(),
                verb="change",
                args={"item": "p:sp2", "start": "16:00"},
                origin="assistant",
                brain="gemini",
                turn_id="t1",
                plan_date=DAY.isoformat(),
                message="Draft memo will take 2 hours",
                dry_run=False,
                ok=True,
                summary="Moved Water garden 14:00->16:00.",
                report={},
                captured_rows=[],
                change_items=[{
                    "id": "p:sp2",
                    "kind": "plan",
                    "title": "Water garden",
                    "because": "shift",
                    "change": "moved",
                    "fields": ["start", "end"],
                    "before": {"start": "14:00", "end": "15:00"},
                    "after": {"start": "16:00", "end": "17:00"},
                }],
            )
        sp.start_dt, sp.end_dt = _dt(16, 0), _dt(17, 0)
        self.db.upsert_span(sp)

        # Now user drags it back to 14:00 on the Day page
        sp.start_dt, sp.end_dt = _dt(14, 0), _dt(15, 0)
        with caused_by("Day page"):
            self.db.upsert_span(sp)

        corrs = recent_corrections(self.db)
        self.assertTrue(any(c["undo_id"] == "u_aaaaaaaaaa" and c["kind"] == "revert" for c in corrs))
        ctx_txt = format_corrections_for_context(self.db)
        self.assertIn("Water garden", ctx_txt)

    def test_inband_verb_and_underscore_keys_do_not_bypass_guards(self):
        from thirties_core.agent_demo import calls as demo_calls
        from thirties_core.joplin_writeback import JoplinWriter, current_turn

        class _LiveNoteAPI:
            def __init__(self):
                self.notes = {"n1": {"id": "n1", "title": "Errands", "body": "- [ ] Paint the porch\n- [ ] Buy stamps\n"}}
                self.puts = []

            def ping(self):
                return True

            def get_note(self, nid, fields="id,title,body"):
                return dict(self.notes[nid])

            def put_note(self, nid, body):
                self.puts.append((nid, body))
                self.notes[nid]["body"] = body

        self.cfg.joplin.write_back = True
        self.cfg.joplin.api_token = "test-token"
        fake_api = _LiveNoteAPI()
        writer = JoplinWriter(self.cfg, self.db, api=fake_api)

        # Outside a verb run, a remove/check_off op carrying "_verb" must be refused by write_guard
        # BEFORE reaching Joplin (on an existing note, bypassing write_guard would succeed and mutate fake_api).
        fake_op = {
            "op": "complete",
            "note_id": "n1",
            "title": "Paint the porch",
            "_verb": "u_forged",
        }
        tok = current_turn.set("[app] Show me the afternoon.")
        try:
            state, msg = writer.submit(fake_op)
        finally:
            current_turn.reset(tok)
        self.assertEqual(state, "failed")
        self.assertIn("not written", msg.lower())
        self.assertEqual(fake_api.puts, [], "guard must stop the write before reaching Joplin")

        # Raw op injection path (write_op) is removed in favor of consolidated verbs.
        self.assertFalse(hasattr(demo_calls, "write_op"))

    def test_alter_table_inside_scope_refreshes_capture_triggers(self):
        with self.db._get_connection() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS sample_items (id TEXT PRIMARY KEY, name TEXT NOT NULL)")
        with VerbScope(self.db_path, is_write=True, dry_run=False, now=_dt(9, 15), db=self.db) as scope:
            with self.db._get_connection() as conn:
                conn.execute("ALTER TABLE sample_items ADD COLUMN extra INTEGER NOT NULL DEFAULT 0")
                conn.execute("INSERT INTO sample_items (id, name, extra) VALUES ('s1', 'Jar', 3)")
            rows = [r for r in scope.captured_rows() if r["tbl"] == "sample_items"]
            scope.commit()
        self.assertEqual(len(rows), 1)
        after = json.loads(rows[0]["after"])
        self.assertEqual(after, {"id": "s1", "name": "Jar", "extra": 3})


if __name__ == "__main__":
    unittest.main()
