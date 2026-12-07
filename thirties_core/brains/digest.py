"""The nightly digest: the assistant's short notebook about how the user likes their day handled.

Once a day, after the user's usual bedtime, the model reads the notebook as it stands, the approved rules and what
happened that day (what they asked, what the assistant did, what they undid or changed back), and rewrites the
notebook: at most 15 lines. Code saves it with ``memory(op="learned")`` as the app's own call (``origin="app"``,
journaled, so it can be undone by id).

Code never decides what goes in the notebook, and never asks the user anything because of it: a closing
"offer rule:" line is kept as written, and the next turn's assistant decides whether and when to offer it.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

META_KEY = "nightly_digest_day"
MAX_LINES = 15
TURN_CHARS = 280  # a long message is cut to this in the digest's input
MAX_TURNS = 60
MAX_CALLS = 60

DIGEST_PROMPT = (
    "You keep a short notebook about how the user likes their day handled. Here is your notebook, their approved\n"
    "rules, and what happened today (what they asked, what you did, and what they undid or changed back). Rewrite\n"
    "the notebook: at most 15 lines, plain sentences, most useful first. Keep what still holds, sharpen what today\n"
    "showed, drop what today contradicted. Write patterns (\"prefers to be asked before evening items move\"), not\n"
    "events. Never copy a rule; rules are kept elsewhere. If today showed the same correction for the second time,\n"
    "add a last line: \"offer rule: <the rule in their terms>\". Reply with the notebook only."
)

_FENCE_RE = re.compile(r"^```[a-z]*\s*|\s*```$", re.IGNORECASE)
_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


def _clip(text: Any, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def _day_turns(tools: Any, day: Any) -> List[str]:
    from thirties_core.memory import ConversationStore, is_internal

    store = ConversationStore(tools.scheduler.state_db)
    rows: List[str] = []
    for conv in store.for_day(day):
        for m in conv.messages:
            if m.get("role") not in ("user", "assistant") or is_internal(m) or m.get("display_only"):
                continue
            text = str(m.get("content") or "").strip()
            if text and not text.startswith("[System check"):
                rows.append(f"{'They' if m['role'] == 'user' else 'You'}: {_clip(text, TURN_CHARS)}")
    return rows[-MAX_TURNS:]


def _day_calls(db: Any, since_iso: str) -> List[str]:
    rows: List[str] = []
    with db._get_connection() as conn:
        for r in conn.execute(
                "SELECT undo_id, origin, summary, message, undone_by, corrects FROM verb_calls "
                "WHERE at >= ? AND dry_run = 0 AND ok = 1 AND verb != 'undo' ORDER BY at", (since_iso,)).fetchall():
            tag = " (they undid it)" if r["undone_by"] else ""
            ask = f' after "{_clip(r["message"], 100)}"' if r["message"] else ""
            who = "the app" if r["origin"] == "app" else "you"
            rows.append(f"- {who}: {_clip(r['summary'], 160)}{ask}{tag}")
    return rows[-MAX_CALLS:]


def _day_corrections(db: Any, since_iso: str) -> List[str]:
    rows: List[str] = []
    with db._get_connection() as conn:
        for r in conn.execute(
                "SELECT c.kind, c.via, c.field, c.assistant_set, c.user_set, v.summary FROM corrections c "
                "LEFT JOIN verb_calls v ON v.undo_id = c.undo_id WHERE c.at >= ? ORDER BY c.at",
                (since_iso,)).fetchall():
            set_to = f" to {_clip(r['user_set'], 40)}" if r["user_set"] else ""
            field = f" ({r['field']})" if r["field"] else ""
            rows.append(f"- {r['kind']}{field}{set_to}, by {r['via'].replace('_', ' ')}; "
                        f"your change was: {_clip(r['summary'] or 'a change', 140)}")
    return rows


def digest_material(tools: Any, now: datetime) -> Dict[str, Any]:
    """What the model reads: the notebook, the rules, and what happened that day."""
    from thirties_core.verbs.plan import today_of
    from thirties_core.verbs.envelope import VerbContext
    from thirties_core.verbs.journal import ensure_schema as ensure_journal_schema

    db = tools.scheduler.state_db
    ensure_journal_schema(db)  # the journal's tables exist before the first verb call
    ctx = VerbContext(scheduler=tools.scheduler)
    day = today_of(ctx, now)
    plan = tools.day_plan
    day_start = plan.day_start if plan.target_date == day else now.replace(hour=0, minute=0, second=0, microsecond=0)
    since = day_start.astimezone(timezone.utc).isoformat()
    sections = tools.services.profile.sections() if getattr(tools, "services", None) else {}
    return {
        "day": day,
        "notebook": (sections.get("What I've learned") or "").strip(),
        "rules": (sections.get("Approved rules") or "").strip(),
        "turns": _day_turns(tools, day),
        "calls": _day_calls(db, since),
        "corrections": _day_corrections(db, since),
    }


def render_material(m: Dict[str, Any]) -> str:
    def block(title: str, rows: Any) -> str:
        body = "\n".join(rows) if isinstance(rows, list) else str(rows or "")
        return f"{title}\n{body.strip() or '(nothing)'}"

    return "\n\n".join([
        block("YOUR NOTEBOOK NOW", m["notebook"]),
        block("THEIR APPROVED RULES (kept elsewhere; never copy them)", m["rules"]),
        block("TODAY: WHAT WAS SAID", m["turns"]),
        block("TODAY: WHAT WAS DONE", m["calls"]),
        block("TODAY: WHAT THEY UNDID OR CHANGED BACK", m["corrections"]),
    ])


def clean_notebook(text: str) -> List[str]:
    """The model's reply as notebook lines (a code fence the model wrapped it in is dropped; nothing else is
    changed). The line count is checked by the caller."""
    text = _FENCE_RE.sub("", (text or "").strip())
    return [ln.rstrip() for ln in text.splitlines() if ln.strip()]


def _ask(engine: Any, material: str, extra: str = "") -> str:
    reply = engine.chat(messages=[{"role": "system", "content": DIGEST_PROMPT + extra},
                                  {"role": "user", "content": material}])
    if not isinstance(reply, dict):
        return ""
    return str(reply.get("content") or "")


def run_nightly_digest(tools: Any, engine: Any, now: datetime, *, force: bool = False) -> Dict[str, Any]:
    """Rewrite the notebook from the day just lived. Returns ``{"ok": bool, "skipped": str, "lines": int,
    "report": dict}``; it never raises (a failed night is tried again the next one)."""
    from thirties_core.inference import TRANSPORT_FAILURE_PREFIXES
    from thirties_core.verbs import VerbContext, run

    if getattr(tools, "scheduler", None) is None:
        return {"ok": False, "skipped": "no database"}
    try:
        mat = digest_material(tools, now)
        db = tools.scheduler.state_db
        day_key = mat["day"].isoformat()
        if not force and db.get_sync_meta(META_KEY) == day_key:
            return {"ok": False, "skipped": "already done for this day"}
        if not (mat["turns"] or mat["calls"] or mat["corrections"]):
            return {"ok": False, "skipped": "nothing happened today"}
        material = render_material(mat)
        reply = _ask(engine, material)
        if reply.startswith(TRANSPORT_FAILURE_PREFIXES):
            return {"ok": False, "skipped": "the model could not be reached"}
        lines = clean_notebook(reply)
        if len(lines) > MAX_LINES:  # the notebook is at most 15 lines: one more try, then the first 15
            lines = clean_notebook(_ask(engine, material, f"\n\nThe notebook must be at most {MAX_LINES} lines.")) \
                or lines
            lines = lines[:MAX_LINES]
        if not lines:
            return {"ok": False, "skipped": "the model wrote no notebook"}
        ctx = VerbContext(scheduler=tools.scheduler, brain="gemini", origin="app",
                          turn_id=f"digest-{day_key}", message="nightly digest", plan_tools=tools,
                          assistant_tools=getattr(tools, "assistant", None),
                          services=getattr(tools, "services", None))
        report = run("memory", {"op": "learned", "text": "\n".join(lines)}, ctx)
        if report.get("ok"):
            db.set_sync_meta(META_KEY, day_key)
        return {"ok": bool(report.get("ok")), "lines": len(lines), "report": report}
    except Exception as e:  # noqa: BLE001
        logger.warning("The nightly digest failed: %s", e)
        return {"ok": False, "skipped": f"failed: {e}"}


def due(tools: Any, now: datetime, bedtime: Optional[datetime] = None) -> bool:
    """Whether tonight's digest is still to run: after the usual bedtime (the Sleep item's start, if the day has
    one), and not yet done for this day."""
    try:
        db = tools.scheduler.state_db
        from thirties_core.verbs import ops
        from thirties_core.verbs.envelope import VerbContext
        from thirties_core.verbs.plan import today_of

        day = today_of(VerbContext(scheduler=tools.scheduler), now)
        if db.get_sync_meta(META_KEY) == day.isoformat():
            return False
        start = bedtime or ops.sleep_start_of(tools.day_plan)
        return now >= start
    except Exception as e:  # noqa: BLE001
        logger.debug("Digest due check failed: %s", e)
        return False
