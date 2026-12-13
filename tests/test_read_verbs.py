"""Read verbs: history (epic, conversation paging), leftovers that were finished later, and open time around Work.

Invented tasks and times only.
"""

from __future__ import annotations

import unittest
from datetime import timedelta
from typing import Any, Dict

from tests.fixtures import DAY, at, make_scheduler
from thirties_core.astronomy import set_debug_time
from thirties_core.memory import ConversationStore
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.plan_tools import PlanTools
from thirties_core.verbs import VerbContext, run as run_verb
from thirties_core.verbs import ops
from thirties_core.verbs.read import v_history, v_look


class ReadVerbCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(set_debug_time, None)
        set_debug_time(at("09:15"))
        self.sched = make_scheduler()
        self.db = self.sched.state_db
        plan, pending = self.sched.build_day_plan(DAY)
        self.pt = PlanTools(plan, pending, self.sched)
        self.ctx = VerbContext(scheduler=self.sched, brain="gemini", plan_tools=self.pt,
                               assistant_tools=self.pt.assistant)

    def span(self, sid: str, title: str, start: str, end: str, *, day_offset: int = 0, status=SpanStatus.PLANNED,
             cat=SpanCategory.TASK, task_id: str = "") -> EventSpan:
        sp = EventSpan(id=sid, title=title, start_dt=at(start, day_offset), end_dt=at(end, day_offset),
                       category=cat, status=status, task_id=task_id or None)
        self.db.upsert_span(sp)
        return sp

    def history(self, **args: Any) -> Dict[str, Any]:
        return v_history(args, self.ctx, undo_id="", dry_run=False)["data"]

    def look(self, **args: Any) -> Dict[str, Any]:
        return v_look(args, self.ctx, undo_id="", dry_run=False)["data"]


class HistoryTests(ReadVerbCase):
    def test_epic_history_answers_through_the_project_tools(self):
        out = self.history(kind="epic")
        self.assertIn("No epics yet", out["text"])

    def _conversation(self, n: int) -> str:
        store = ConversationStore(self.db)
        conv = store.create(DAY)
        for i in range(n):
            conv.messages.append({"role": "user", "content": f"message {i}"})
            conv.messages.append({"role": "assistant", "content": f"reply {i}"})
        store.save(conv)
        return conv.id

    def test_conversation_defaults_to_the_latest_forty(self):
        cid = self._conversation(30)  # 60 messages
        out = self.history(kind="conversation", id=cid)
        self.assertEqual(len(out["messages"]), 40)
        self.assertEqual(out["total"], 60)
        self.assertEqual(out["offset"], 20)
        self.assertTrue(out["truncated"])
        self.assertEqual(out["messages"][-1]["text"], "reply 29")

    def test_conversation_pages_with_offset_and_limit(self):
        cid = self._conversation(30)
        first = self.history(kind="conversation", id=cid, offset=0, limit=10)
        self.assertEqual([m["text"] for m in first["messages"][:2]], ["message 0", "reply 0"])
        self.assertTrue(first["truncated"])
        last = self.history(kind="conversation", id=cid, offset=50, limit=10)
        self.assertEqual(len(last["messages"]), 10)
        self.assertEqual(last["offset"] + len(last["messages"]), last["total"])

    def test_short_conversation_is_not_truncated(self):
        cid = self._conversation(3)
        out = self.history(kind="conversation", id=cid)
        self.assertEqual(out["total"], 6)
        self.assertFalse(out["truncated"])

    def test_system_checks_and_quiet_turns_do_not_crowd_out_real_messages(self):
        store = ConversationStore(self.db)
        conv = store.create(DAY)
        conv.messages.append({"role": "user", "content": "hello there"})
        conv.messages.append({"role": "assistant", "content": "hi"})
        for _ in range(60):
            conv.messages.append({"role": "user", "content": "[System check, not from the user] Moment: tick."})
            conv.messages.append({"role": "assistant", "content": "[quiet]"})
        store.save(conv)
        out = self.history(kind="conversation", id=conv.id)
        self.assertEqual([m["text"] for m in out["messages"]], ["hello there", "hi"])
        self.assertEqual(out["total"], 2)

    def test_conversation_paging_works_through_verb_dispatch(self):
        cid = self._conversation(15)
        res = run_verb("history", {"kind": "conversation", "id": cid, "offset": 2, "limit": 5}, self.ctx)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["data"]["messages"]), 5)
        self.assertEqual(res["data"]["offset"], 2)
        self.assertEqual(res["data"]["total"], 30)
        self.assertTrue(res["data"]["truncated"])


class LeftoverTests(ReadVerbCase):
    def leftovers(self):
        return self.look(scope="leftovers")["leftovers"]

    def test_unmarked_item_from_yesterday_is_a_leftover(self):
        self.span("a1", "Sort the garage shelves", "10:00", "11:00", day_offset=-1)
        self.assertEqual([i["title"] for i in self.leftovers()], ["Sort the garage shelves"])

    def test_item_finished_on_a_later_day_does_not_resurface(self):
        self.span("a1", "Sort the garage shelves", "10:00", "11:00", day_offset=-2)
        self.span("a2", "Sort the garage shelves", "10:00", "11:00", day_offset=-1, status=SpanStatus.DONE)
        self.assertEqual(self.leftovers(), [])

    def test_item_finished_later_by_task_id_does_not_resurface(self):
        tid = "0123456789abcdef"
        self.span("a1", "Water the ferns", "10:00", "11:00", day_offset=-2, task_id=tid)
        self.span("a2", "Water ferns (reworded)", "12:00", "12:30", day_offset=-1, status=SpanStatus.DONE, task_id=tid)
        self.assertEqual(self.leftovers(), [])

    def test_skipped_item_done_later_the_same_day_does_not_resurface(self):
        self.span("a1", "Call the plumber", "10:00", "10:30", day_offset=-1, status=SpanStatus.SKIPPED)
        self.span("a2", "Call the plumber", "15:00", "15:30", day_offset=-1, status=SpanStatus.DONE)
        self.assertEqual(self.leftovers(), [])

    def test_done_before_the_leftover_does_not_hide_it(self):
        self.span("a1", "Call the plumber", "10:00", "10:30", day_offset=-2, status=SpanStatus.DONE)
        self.span("a2", "Call the plumber", "10:00", "10:30", day_offset=-1)
        self.assertEqual([i["id"] for i in self.leftovers()], ["p:a2"])


class OpenTimeTests(ReadVerbCase):
    def setUp(self):
        super().setUp()
        self.span("w1", "Work", "09:00", "17:00", cat=SpanCategory.WORK)
        self.span("t1", "Draft the newsletter", "10:00", "11:00")

    def test_look_free_does_not_report_work_hours(self):
        out = self.look(scope="open_time", after="08:00", before="20:00")
        starts = [(f["start"], f["end"]) for f in out["free"]]
        self.assertEqual(starts, [("08:00", "08:30"), ("17:00", "20:00")])

    def test_work_is_still_a_span_on_the_plan(self):
        out = self.look(scope="plan")
        self.assertIn("Work", [i["title"] for i in out["items"]])

    def test_open_stretches_keeps_work_open_by_default(self):
        plan, _ = self.sched.build_day_plan(DAY)
        lo, hi = at("08:00"), at("20:00")
        default = ops.open_stretches(plan, lo, hi)
        self.assertTrue(any(a <= at("12:00") < b for a, b in default))
        strict = ops.open_stretches(plan, lo, hi, exclude_work=True)
        self.assertFalse(any(a <= at("12:00") < b for a, b in strict))


class LocalTimestampHistoryTests(ReadVerbCase):
    def test_changes_and_item_history_return_local_timestamps(self):
        from datetime import timezone
        from thirties_core.verbs.journal import ensure_schema, format_corrections_for_context, local_iso

        db = self.sched.state_db
        ensure_schema(db)
        self.span("s1", "Polish brass lamp", "13:30", "14:00")
        utc_at = at("13:40").astimezone(timezone.utc).isoformat()
        want = local_iso(utc_at, self.sched.tz)
        self.assertNotIn("+00:00", want)
        self.assertIn("13:40:00", want)

        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO verb_calls (undo_id, at, verb, args, origin, brain, turn_id, plan_date, message, dry_run, ok, summary, report) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?)",
                ("u_tz1", utc_at, "place", "{}", "assistant", "claude", "t1", DAY.isoformat(), "", "Placed item", "{}"),
            )
            conn.execute(
                "INSERT INTO change_items (undo_id, item_id, kind, title, because, change, fields, before, after, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("u_tz1", "p:s1", "span", "Polish brass lamp", "named", "added", "[]", "{}", "{}", utc_at),
            )
            conn.execute(
                "INSERT INTO corrections (at, undo_id, item_id, kind, via, field, assistant_set, user_set, by_undo_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (utc_at, "u_tz1", "p:s1", "undo", "Day page", "start", "13:30", "14:30"),
            )

        res_changes = run_verb("history", {"kind": "changes", "days": 2}, self.ctx)
        self.assertTrue(res_changes["ok"], res_changes)
        rec = next(c for c in res_changes["data"]["changes"] if c["undo_id"] == "u_tz1")
        self.assertEqual(rec["at"], want)

        res_item = run_verb("history", {"kind": "item", "id": "p:s1"}, self.ctx)
        self.assertTrue(res_item["ok"], res_item)
        self.assertEqual(res_item["data"]["verb_changes"][0]["at"], want)

        res_corr = run_verb("history", {"kind": "corrections", "days": 7}, self.ctx)
        self.assertTrue(res_corr["ok"], res_corr)
        self.assertEqual(res_corr["data"]["corrections"][0]["at"], want)
        self.assertIn("13:40", res_corr["data"]["text"])
        self.assertIn("13:40", format_corrections_for_context(db, tz=self.sched.tz))


if __name__ == "__main__":
    unittest.main()
