"""Design C lenses pipeline: READ → LENSES → DECIDE → EMIT → SAY.

Fast path (CPU): READ + DECIDE + EMIT + SAY (~2.2 s).
Full path (GPU): READ + 0–3 lenses + DECIDE + EMIT + SAY (~3.9 s max).

Returns '[quiet]' literally when the model decides to say nothing.
Rule 22: the DECIDE prompt instructs telling_fact turns to use only record verbs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from thirties_core.brains.slm.lenses import (
    DECIDE_SCHEMA,
    DECIDE_SYSTEM,
    EMIT_SYSTEM,
    LENS_SCHEMA,
    LENSES,
    READ_SCHEMA,
    READ_SYSTEM,
    SAY_MOMENT_SYSTEM,
    SAY_SYSTEM,
    Lens,
)
from thirties_core.brains.slm.parse import extract_json

logger = logging.getLogger(__name__)

QUIET = "[quiet]"

# Flag: self-consistency sampling at DECIDE (enable once measured)
SELF_CONSISTENCY = False
# Flag: thinking tokens at DECIDE (enable after SamplerConfig probe)
DECIDE_THINKING = False


@dataclass
class TurnResult:
    reply: str
    decision: str = ""
    lenses_used: List[str] = field(default_factory=list)
    verb_reports: List[Dict[str, Any]] = field(default_factory=list)
    stage_seconds: Dict[str, float] = field(default_factory=dict)
    trace: Dict[str, Any] = field(default_factory=dict)


def run_turn(
    rt: Any,
    sessions: Dict[str, Any],
    ctx: Dict[str, Any],
    text: str,
    verb_context: Any,
) -> TurnResult:
    """Run one pipeline turn.

    rt      -- ConversationRuntime
    sessions -- dict name -> ParserSession (pre-warmed read/decide/say + per-lens)
    ctx     -- compact context dict from compact.build()
    text    -- the user's message (already in ctx['message'] if set by caller)
    verb_context -- VerbContext for verbs.run calls
    """
    import time

    result = TurnResult(reply="")
    ctx = dict(ctx)
    ctx["message"] = text

    # ------------------------------------------------------------------
    # 1. READ
    # ------------------------------------------------------------------
    t0 = time.time()
    read_session = _get_session(rt, sessions, "read", READ_SYSTEM, kind="read")
    read_input = _read_input(ctx)
    read_raw = read_session.ask(read_input)
    read_obj = _parse_or(read_raw, {"moment": "unclear", "items": [], "lenses": []})
    result.stage_seconds["read"] = round(time.time() - t0, 2)

    moment = str(read_obj.get("moment") or "unclear")
    chosen_lenses: List[str] = list(read_obj.get("lenses") or [])[:3]
    result.trace["read"] = read_obj

    # ------------------------------------------------------------------
    # 2. LENSES (GPU only; skip on CPU fast path)
    # ------------------------------------------------------------------
    device = getattr(rt, "device", "gpu")
    lens_answers: Dict[str, str] = {}
    if device != "cpu" and chosen_lenses:
        t1 = time.time()
        for lens_name in chosen_lenses:
            lens: Optional[Lens] = LENSES.get(lens_name)
            if lens is None:
                continue
            session = _get_session(rt, sessions, f"lens_{lens_name}", lens.system, kind="lens")
            lens_input = _lens_input(lens, ctx)
            raw = session.ask(lens_input)
            parsed = _parse_or(raw, {"answer": "", "confidence": "low"})
            lens_answers[lens_name] = (
                f"{parsed.get('answer', '')} [{parsed.get('confidence', 'low')}]"
            )
        result.stage_seconds["lenses"] = round(time.time() - t1, 2)
        result.lenses_used = list(lens_answers.keys())
    result.trace["lens_answers"] = lens_answers

    # ------------------------------------------------------------------
    # 3. DECIDE
    # ------------------------------------------------------------------
    t2 = time.time()
    decide_session = _get_session(rt, sessions, "decide", DECIDE_SYSTEM, kind="decide")
    decide_input = _decide_input(ctx, moment, lens_answers)
    decide_raw = decide_session.ask(decide_input)
    decide_obj = _parse_or(decide_raw, {"decision": "chat_only", "reason": "", "verbs": []})
    result.stage_seconds["decide"] = round(time.time() - t2, 2)
    result.decision = str(decide_obj.get("decision") or "chat_only")
    result.trace["decide"] = decide_obj

    # Normalize: bare strings from Gemma → coerce to dict form
    verb_list: List[Dict[str, Any]] = []
    for _v in list(decide_obj.get("verbs") or []):
        if isinstance(_v, str):
            verb_list.append({"name": _v, "what": ""})
        elif isinstance(_v, dict):
            verb_list.append(_v)

    # ------------------------------------------------------------------
    # 4. EMIT
    # ------------------------------------------------------------------
    t3 = time.time()
    verb_reports: List[Dict[str, Any]] = []
    for verb_def in verb_list[:4]:
        name = str(verb_def.get("name") or "")
        what = str(verb_def.get("what") or "")
        schema = _verb_schema(name)
        if schema is None:
            continue
        emit_session = _get_emit_session(rt, sessions, name, schema)
        what_line = f"What: {what}" if what else ""
        now_line = f"Now: {ctx.get('now', '')}" if ctx.get("now") else ""
        plan_lines = "\n".join(ctx.get("day_rows", []))
        plan_block = f"Plan:\n{plan_lines}" if plan_lines else ""
        emit_input = "\n".join(p for p in [
            f"Verb: {name}", what_line, now_line, plan_block, f"Message: {text}"
        ] if p)
        raw_args = emit_session.ask(emit_input)
        args = _parse_or(raw_args, {})
        # Execute
        report = _run_verb(name, args, verb_context)
        verb_reports.append(report)
        # Refused? feed back once
        if not report.get("ok") and report.get("error"):
            reason = (report["error"] or {}).get("message", "refused")
            retry_raw = emit_session.ask(f"{emit_input}\nRefused: {reason}. Adjust and retry.")
            retry_args = _parse_or(retry_raw, {})
            retry_report = _run_verb(name, retry_args, verb_context)
            if retry_report.get("ok"):
                verb_reports[-1] = retry_report
            else:
                verb_reports[-1]["retry_refused"] = True
        # dry_run replan: loop back to DECIDE (simplified: just continue)
    result.stage_seconds["emit"] = round(time.time() - t3, 2)
    result.verb_reports = verb_reports
    result.trace["verb_reports"] = verb_reports

    # ------------------------------------------------------------------
    # 5. SAY
    # ------------------------------------------------------------------
    t4 = time.time()
    is_moment = moment == "background_moment" or text.lstrip().startswith("[System check")
    say_session = _get_session(
        rt, sessions,
        "say_moment" if is_moment else "say",
        SAY_MOMENT_SYSTEM if is_moment else SAY_SYSTEM,
        kind="say",
    )
    say_input = _say_input(ctx, result.decision, verb_reports, text)
    reply = say_session.ask(say_input).strip()

    # Orchestration check (THE_LINE MAY 2): SAY claims change that no report shows, feed back once
    reply = _orchestration_check(say_session, say_input, reply, verb_reports)

    result.stage_seconds["say"] = round(time.time() - t4, 2)

    # Strip [quiet] appended to other content (SAY must only use it as the entire reply)
    if reply != QUIET and QUIET in reply:
        reply = reply.replace(QUIET, "").strip()

    # Forward [quiet] unchanged for moments; never emit [quiet] on regular turns unless reply is empty
    if is_moment and (reply == QUIET or not reply.strip()):
        result.reply = QUIET
    elif reply == QUIET:
        result.reply = "Got it."
    else:
        result.reply = reply or "Got it."

    result.trace["say"] = reply
    return result


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _get_session(rt: Any, sessions: Dict[str, Any], key: str, system: str, kind: str = "") -> Any:
    if key not in sessions:
        from thirties_core.brains.slm.runtime import ParserSession
        sessions[key] = ParserSession(rt, system, kind=kind)
    return sessions[key]


_VERB_HINTS: Dict[str, str] = {
    "place": 'JSON keys: {"title": str, "start": "HH:MM", "minutes": int, "overlap": "share"|"leave"|"make_room", "day": "YYYY-MM-DD" (optional)}',
    "change": 'JSON keys: {"item": "p:...", "start": "HH:MM" (optional), "minutes": int (optional), "day": "YYYY-MM-DD" (optional), "followers": "stay"|"shift"|"make_room" (optional)}',
    "take_off": 'JSON keys: {"item": "p:...", "mode": "skip"|"drop"}',
    "record": 'JSON keys: {"item": "p:...", "status": "done"|"in_progress"|"skipped"|"not_done", "actual_start": "HH:MM" (optional), "actual_end": "HH:MM" (optional), "note": str (optional)}',
    "record_day": 'JSON keys: {"kind": "wake"|"work_start"|"work_end"|"bed", "time": "HH:MM"}',
    "quiet": 'JSON keys: {"until": "HH:MM", "scope": "all"|"checkins" (optional)}',
    "time_off": 'JSON keys: {"op": "on_site"|"off"|"away", "from": "YYYY-MM-DD", "to": "YYYY-MM-DD" (optional)}',
}

def _get_emit_session(rt: Any, sessions: Dict[str, Any], verb_name: str,
                      schema: Dict[str, Any]) -> Any:
    key = f"emit_{verb_name}"
    if key not in sessions:
        if hasattr(rt, "engine"):
            from thirties_core.brains.slm.runtime import ParserSession
            hint = _VERB_HINTS.get(verb_name, "")
            sys_prompt = f"{EMIT_SYSTEM} {hint}".strip()
            sessions[key] = ParserSession(rt, sys_prompt, kind="emit")
        else:
            from thirties_core.brains.slm.runtime import EmitSession
            sessions[key] = EmitSession(rt, EMIT_SYSTEM, schema)
    return sessions[key]


def _parse_or(raw: Any, default: Dict) -> Dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        parsed = extract_json(raw)
        if isinstance(parsed, dict):
            return parsed
    return dict(default)


def _read_input(ctx: Dict[str, Any]) -> str:
    parts = [
        f"Now: {ctx.get('now', '')}",
        "Day:\n" + "\n".join(ctx.get("day_rows", [])),
        f"Message: {ctx.get('message', '')}",
    ]
    return "\n".join(p for p in parts if p.strip())


def _lens_input(lens: Lens, ctx: Dict[str, Any]) -> str:
    s = lens.slice(ctx)
    return s[:lens.max_chars]


def _decide_input(ctx: Dict[str, Any], moment: str, lens_answers: Dict[str, str]) -> str:
    parts = [
        f"Moment: {moment}",
        f"Now: {ctx.get('now', '')}",
        "Day:\n" + "\n".join(ctx.get("day_rows", [])),
        f"Free: {ctx.get('free', '')}",
    ]
    if lens_answers:
        parts.append("Lens answers:")
        for name, answer in lens_answers.items():
            parts.append(f"  {name}: {answer}")
    parts.append(f"Message: {ctx.get('message', '')}")
    return "\n".join(p for p in parts if p.strip())


def _say_input(ctx: Dict[str, Any], decision: str, reports: List[Dict[str, Any]],
               message: str) -> str:
    parts = [f"Message: {message}"]
    ok_reports = [r for r in reports if r.get("ok")]
    if ok_reports:
        for r in ok_reports:
            summary = r.get("summary") or ""
            if summary:
                parts.append(f"Done: {summary}")
    else:
        parts.append("No changes were made.")
    return "\n".join(p for p in parts if p.strip())


def _run_verb(name: str, args: Any, verb_context: Any) -> Dict[str, Any]:
    if verb_context is None:
        return {"ok": False, "verb": name, "error": {"code": "no_context",
                                                      "message": "No verb context."}}
    if not isinstance(args, dict):
        args = {}
    try:
        from thirties_core import verbs
        return verbs.run(name, args, verb_context)
    except Exception as e:
        logger.warning("[pipeline] verb %s failed: %s", name, e)
        return {"ok": False, "verb": name, "error": {"code": "exception", "message": str(e)}}


def _verb_schema(name: str) -> Optional[Dict[str, Any]]:
    try:
        from thirties_core.verbs.specs import SPECS_BY_NAME
        spec = SPECS_BY_NAME.get(name)
        if spec is None:
            return None
        return spec.get("parameters") or {}
    except Exception:
        return {}


def _orchestration_check(session: Any, say_input: str, reply: str,
                          reports: List[Dict[str, Any]]) -> str:
    """Feed back once if SAY claims a change that no report shows."""
    if reply == QUIET:
        return reply
    changed_ids = set()
    for r in reports:
        for item in r.get("changed") or []:
            if isinstance(item, dict):
                changed_ids.add(item.get("id") or item.get("item_id") or "")
            elif isinstance(item, str):
                changed_ids.add(item)
    # Very simple heuristic: if reply mentions "moved" or "placed" but no reports changed anything
    if ("moved" in reply.lower() or "placed" in reply.lower() or "changed" in reply.lower()):
        if not changed_ids and reports and not any(r.get("ok") for r in reports):
            corrected = session.ask(
                say_input + "\nNotice: nothing was changed. Revise your reply.")
            corrected = corrected.strip()
            if corrected:
                return corrected
    return reply
