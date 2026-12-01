"""What Thirties has on record for each item on the user's free-time lists ("menu" lists), for the day's options.

Every open item on those lists goes to the model, in the lists' own order, and the model picks. Python only reports
what is stored, as dated events:

- **last done**: the latest done mark on the plan (a span marked done, with its finishing time when one was
  recorded) or the item's done record in its history (a date only), saying which;
- **morning plans listing it**: every stored day proposal (sync_meta ``day_proposal:<date>``) that held it, except
  those a since-retired rule made (``RETIRED_KEY``),
  newest first: when that plan was made and for what time, then what happened to it afterwards, each with its time:
  from the change log (plan_log.py; kept ``plan_log.KEEP_DAYS`` days on this device), else the put-off
  records, else the item as it stands on that day's plan;
- **length**: one the user gave (a lasting fact or an estimate) or the statistics of past times; otherwise the line
  says none is on record, and the model sets the duration.

Nothing here ranks, filters or judges an item: each line is a stored fact with its time.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.clock import format_clock, format_duration
from thirties_core.plan_log import KEEP_DAYS, changes_for

RETIRED_KEY = "retired_proposals"  # {"YYYY-MM-DD": [task_id, ...]}: offers a since-retired rule made, left out
HEADING = ("Free-time menu: the user's menu lists, whole and unranked, each entry followed by its record. "
           "Choose any that suit the free time, or none; supply a length wherever the record has none.")


def _day(d: date) -> str:
    return f"{d:%a %b} {d.day}"


class FreeTimeRecord:
    """Reads the stored morning plans and done marks once, then answers for each item."""

    def __init__(self, assistant, tz, today: date) -> None:
        self.a = assistant
        self.db = assistant._db
        self.tz = tz
        self.today = today
        self.proposals = self._proposals()
        self.retired = self._retired()
        self.done_spans = self._done_spans()

    # --- reading ---

    def _local(self, iso: str) -> Optional[datetime]:
        try:
            t = datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            return None
        return t.astimezone(self.tz) if t.tzinfo else t.replace(tzinfo=self.tz)

    def _proposals(self) -> List[Tuple[date, Dict[str, Any]]]:
        """Every stored morning plan, newest day first."""
        if self.db is None:
            return []
        out = []
        with self.db._get_connection() as conn:
            rows = conn.execute("SELECT key, value FROM sync_meta WHERE key LIKE 'day_proposal:%'").fetchall()
        for key, value in rows:
            try:
                day, data = date.fromisoformat(key.split(":", 1)[1]), json.loads(value)
            except (ValueError, IndexError):
                continue
            if isinstance(data, dict) and data.get("items"):
                out.append((day, data))
        return sorted(out, key=lambda p: p[0], reverse=True)

    def _retired(self) -> Dict[str, set]:
        """Day to the item ids a since-retired selection rule put in that day's plan (sync_meta ``RETIRED_KEY``,
        written when the user's history is cleaned up). Those offers were never the user's to turn down, so they
        aren't listed."""
        raw = self.db.get_sync_meta(RETIRED_KEY) if self.db is not None else None
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(d): {str(i) for i in ids} for d, ids in data.items() if isinstance(ids, list)}

    def _done_spans(self) -> List[Dict[str, Any]]:
        """The stored plan items marked done or partly done."""
        if self.db is None:
            return []
        with self.db._get_connection() as conn:
            try:
                rows = conn.execute("SELECT data FROM spans WHERE deleted = 0 AND "
                                    "json_extract(data, '$.status') IN ('done', 'partial')").fetchall()
            except sqlite3.OperationalError:  # no JSON functions in this SQLite: read them all
                rows = conn.execute("SELECT data FROM spans WHERE deleted = 0").fetchall()
        out = []
        for (raw,) in rows:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if d.get("status") in ("done", "partial"):
                out.append(d)
        return out

    @staticmethod
    def _same(d: Dict[str, Any], task_id: str, title: str) -> bool:
        return bool(task_id and d.get("task_id") == task_id) or \
            str(d.get("title") or "").strip().lower() == title.strip().lower()

    # --- the facts ---

    def last_done(self, task_id: str, title: str) -> str:
        best: Optional[Tuple[date, str]] = None
        for d in self._spans_of(task_id, title):
            start = self._local(d.get("start_dt") or "")
            if start is None:
                continue
            word = "done" if d.get("status") == "done" else "partly done"
            end = self._local(d.get("actual_end") or "")
            lead = "" if word == "done" else f"{word}, "
            text = (f"{lead}finished {format_clock(end)}, {_day(end.date())} (a {word} mark on the plan)"
                    if end is not None else
                    f"{lead}{_day(start.date())}, planned for {format_clock(start)} (a {word} mark on the plan, "
                    "no finishing time recorded)")
            if best is None or start.date() > best[0]:
                best = (start.date(), text)
        history = self.db.get_task_history(task_id) if (self.db is not None and task_id) else None
        if history is not None and history.completed_date:
            try:
                on = date.fromisoformat(history.completed_date[:10])
            except ValueError:
                on = None
            if on is not None and (best is None or on > best[0]):
                best = (on, f"{_day(on)} (from its completion history, day only)")
        return best[1] if best else "no done record"

    def _spans_of(self, task_id: str, title: str) -> List[Dict[str, Any]]:
        return [d for d in self.done_spans if self._same(d, task_id, title)]

    def offers(self, task_id: str, title: str) -> List[str]:
        """Stored morning plans that held the item, newest first, with the events after each."""
        out = []
        for day, data in self.proposals:
            item = next((i for i in data["items"] if isinstance(i, dict) and self._same(i, task_id, title)), None)
            if item is None:
                continue
            retired = self.retired.get(day.isoformat(), set())
            if task_id in retired or str(item.get("task_id") or "") in retired:
                continue  # put there by a since-retired rule, not an offer the user turned down
            shown = self._local(data.get("offered_at") or "")
            at = self._local(item.get("start") or "")
            made = (f"{_day(shown.date())}, drawn up {format_clock(shown)}" if shown is not None
                    else f"{_day(day)} (when it was drawn up isn't stored)")
            head = made + (f", slot {format_clock(at)}" if at is not None else "")
            out.append(head + "; what followed: " + self._afterwards(day, data, item, shown))
        return out

    def none_offered(self) -> str:
        if not self.proposals:
            return "none stored"
        return f"none stored (stored morning plans reach back to {_day(self.proposals[-1][0])})"

    def _since(self, shown: Optional[datetime], when: datetime) -> str:
        if shown is None:
            return ""
        minutes = int((when - shown).total_seconds() // 60)
        if minutes < 0:
            return ""
        return f", {minutes} minutes later" if minutes < 120 else f", {format_duration(minutes)} later"

    def _when(self, t: datetime, day: date) -> str:
        return format_clock(t) + ("" if t.date() == day else f" on {_day(t.date())}")

    def _afterwards(self, day: date, data: Dict[str, Any], item: Dict[str, Any], shown: Optional[datetime]) -> str:
        state = data.get("state")
        if state != "applied":
            return f"that plan was stored as {state or 'not answered'}, so it never reached the day"
        title = str(item.get("title") or "")
        since = shown.astimezone(timezone.utc).isoformat() if shown is not None else ""
        events = []
        for row in (changes_for(self.db, title=title, plan_date=day.isoformat(), since=since) if title else []):
            what, after = row["change"], row["after"]
            at = self._local(row["at"])
            if at is None or what == "added":
                continue
            if what == "removed":
                events.append(f"taken off {self._when(at, day)}{self._since(shown, at)}")
                continue
            if "moved" in what and after.get("start_dt"):
                to = self._local(after["start_dt"])
                if to is not None:
                    events.append(f"moved to {format_clock(to)}, change made {self._when(at, day)}"
                                  f"{self._since(shown, at)}")
            if "marked " in what:
                status = after.get("status") or ""
                if status == "done":
                    end = self._local(after.get("actual_end") or "") or at
                    events.append(f"finished {self._when(end, day)}{self._since(shown, end)}")
                elif status == "partial":
                    events.append(f"recorded as partly done {self._when(at, day)}{self._since(shown, at)}")
                elif status:
                    events.append(f"recorded as {status} {self._when(at, day)}{self._since(shown, at)}")
        if events:
            return "; ".join(events)
        return self._as_it_stands(day, item, shown)

    def _as_it_stands(self, day: date, item: Dict[str, Any], shown: Optional[datetime]) -> str:
        """No change logged after the plan: the put-off records, else the item as it is on that day's plan."""
        task_id, title = str(item.get("task_id") or ""), str(item.get("title") or "")
        if self.db is not None and task_id:
            with self.db._get_connection() as conn:
                rows = conn.execute("SELECT kind, at FROM put_offs WHERE task_id = ? AND from_day = ? ORDER BY at",
                                    (task_id, day.isoformat())).fetchall()
            said = []
            for kind, at_iso in rows:
                at = self._local(at_iso)
                said.append(f"recorded as {kind}" + (f" {self._when(at, day)}{self._since(shown, at)}"
                                                     if at is not None else " (no time stored)"))
            if said:
                return "; ".join(said)
        span = self._span_on(day, task_id, title)
        if span is not None:
            status = span.status.value
            if status == "done":
                return (f"finished {self._when(span.actual_end.astimezone(self.tz), day)}" if span.actual_end
                        else "recorded as done (no time stored)")
            if status != "planned":
                return f"recorded as {status} (no time stored)"
            return "still open, nothing recorded" if day < self.today else "on that day's plan, nothing recorded yet"
        if (self.today - day).days > KEEP_DAYS:
            return f"unknown, the change log keeps {KEEP_DAYS} days"
        return "gone from that day's plan; this device's change log has no entry for it"

    def _span_on(self, day: date, task_id: str, title: str):
        if self.db is None:
            return None
        start = datetime.combine(day, datetime.min.time(), tzinfo=self.tz)
        for span in self.db.get_spans_between(start, start + timedelta(days=1, hours=6)):
            if span.start_dt.astimezone(self.tz).date() == day and \
                    ((task_id and span.task_id == task_id) or span.title.strip().lower() == title.strip().lower()):
                return span
        return None

    def length(self, task, title: str) -> str:
        """The length the user gave, else the statistics' figure; else a line that starts with "none"."""
        said = self.a.lasting_facts(task.title if task is not None else title).minutes
        if said:
            return f"{format_duration(said)} (the user said)"
        from thirties_core.efforts import estimate_for
        rec = estimate_for(self.db, task.id) if task is not None else None
        minutes = int((rec or {}).get("minutes") or 0)
        if minutes:
            return f"{format_duration(minutes)} (the user's estimate)"
        typical = self.a.typical_duration(title) if self.a.pt.scheduler else None
        if typical:
            return f"about {format_duration(int(typical))} (from the times recorded for it)"
        return "none on record; you choose it"

    def lines(self, name: str, c: Dict[str, Any]) -> List[str]:
        """An item and what's on record for it, as lines under the heading."""
        task = c.get("task")
        task_id = task.id if task is not None else ""
        where = f" [{c['where']}]" if c.get("where") else ""
        return [f"- {name}{where}" + (f" task_id={task_id}" if task_id else ""),
                f"  last done: {self.last_done(task_id, c['title'])}",
                *self._offer_lines(task_id, c["title"]),
                f"  usual length: {self.length(task, c['title'])}"]

    def _offer_lines(self, task_id: str, title: str) -> List[str]:
        offers = self.offers(task_id, title)
        if not offers:
            return [f"  morning plans listing it: {self.none_offered()}"]
        return ["  morning plans listing it (newest first):"] + [f"    - {o}" for o in offers]


__all__ = ["FreeTimeRecord", "HEADING"]
