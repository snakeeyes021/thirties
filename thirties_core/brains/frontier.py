"""Frontier brain: drives a large model (Gemini today) with a principles prompt and the 21 consolidated verbs.

Per docs/THE_LINE.md, this module only orchestrates. Each turn it:

1. builds the model's context (``brains/context.py``: the principles prompt, their rules and ways, the day with
   its marks, what changed since the last turn, recent corrections);
2. lets the model call verbs, and runs exactly what it called through ``verbs.run`` (every write reports what
   it changed, what clashes or breaks are left, and an undo id);
3. feeds the model its reports, and asks again, once and neutrally, when the reply and the reports disagree
   (a claimed change no report shows; a conflict or broken fact left that the reply doesn't mention) or when the
   reply is empty or unreadable.

Nothing the model writes is ever deleted or substituted. The only edits to a reply are a declared private block
(``<read>...</read>``, the model's reading of the situation, logged and never shown) and the ``[quiet]`` protocol
token, which means "send nothing".
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.astronomy import get_current_time
from thirties_core.inference import InferenceEngine
from thirties_core.models import TaskItem
from thirties_core.plan_tools import TOOL_SPECS, PlanTools  # noqa: F401 (TOOL_SPECS stays importable from here for its other readers)
from thirties_core.brains import context as ctxbuild

logger = logging.getLogger(__name__)

MAX_ROUNDS = 6        # model calls in one pass of a turn (a lookup, the changes, the answer)
RETRY_ROUNDS = 3      # model calls in a retry
QUIET = "[quiet]"     # the protocol token for "nothing to say": the whole reply, and nothing else


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


class FrontierBrain:
    """Single-prompt brain for large-context frontier models."""

    CHECK_PREFIX = "[System check, not from the user] "

    def __init__(
        self,
        tools: PlanTools,
        inference_engine: InferenceEngine,
        tasks: Optional[List[TaskItem]] = None,
        active_notes: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.tools = tools
        self.inference_engine = inference_engine
        self.tasks = list(tasks or [])
        self.active_notes = list(active_notes or [])
        self.messages: List[Dict[str, Any]] = []
        self.last_undo_ids: List[str] = []   # the undo ids of the last turn's real writes (the chat's Undo buttons)
        self.last_reports: List[Dict[str, Any]] = []  # that turn's verb reports, in order (the eval reads these)
        self._earlier_days: Optional[Dict[str, Any]] = None
        self._turn: Dict[str, Any] = {}
        self.reset()
        # --- a small helper call to the same engine and model (occasion_helper.py) ---
        from thirties_core.occasion_helper import offer
        offer(tools, self.ask_json)
        # --- end helper call ---

    def ask_json(self, system: str, user: str) -> Optional[Dict[str, Any]]:
        """One small call to the same engine and model as the main turn: the first JSON object of the reply, or
        None on any failure (an error, a timeout, the engine unavailable). It goes through the same engine, so it
        counts like any other call (the usage-limit fallback applies)."""
        from thirties_core.occasion_helper import first_json
        try:
            reply = self.inference_engine.chat(messages=[{"role": "system", "content": system},
                                                         {"role": "user", "content": user}])
        except Exception as e:
            logger.info("The helper call failed: %s", e)
            return None
        if not isinstance(reply, dict) or reply.get("error"):
            return None
        return first_json(reply.get("content"))

    def reset(self) -> None:
        """Start a fresh transcript with an up-to-date system prompt."""
        self.messages = [{"role": "system", "content": self.build_system_prompt()}]

    # ------------------------------------------------------------------------------------------------------
    # the model's context
    # ------------------------------------------------------------------------------------------------------

    def _call_lines(self) -> bool:
        """Whether this engine's transport carries tool calls as CALL lines in text (every transport today).
        Native function calling gets the declarations alone; a text transport also gets the compact menu."""
        return not getattr(self.inference_engine, "native_tools", False)

    def _thoughts_native(self) -> bool:
        """Whether the engine returns the model's own thinking apart from its reply."""
        return bool(getattr(self.inference_engine, "returns_thoughts", False))

    def _transport_note(self) -> str:
        """The static part of the prompt that depends on how the engine carries calls and thoughts."""
        from thirties_core.verbs import specs

        parts: List[str] = []
        if not self._thoughts_native():
            parts.append("## YOUR PRIVATE READ\nStart every message with one private block, "
                         "<read>...</read>: your read of the situation (the four questions under \"Read the "
                         "situation first\") in a few lines. The user never sees it. Then your tool calls, then "
                         "your reply to the user.")
        if self._call_lines():
            parts.append(
                "## HOW TO CALL THE TOOLS\n"
                "Put each tool call on its own line, exactly in this form, before your reply:\n"
                "CALL place {\"title\": \"Guitar practice\", \"start\": \"16:00\", \"minutes\": 30, "
                "\"overlap\": \"make_room\"}\n"
                "CALL record {\"item\": \"p:3fa9c1d2e4b0\", \"status\": \"started\", \"started_at\": \"10:44\"}\n"
                "CALL lines are hidden from the user. After your calls run you get each tool's report as JSON, "
                "and then write your reply.\n\n"
                "Tools:\n" + specs.render_verb_menu())
        return "\n\n".join(parts)

    def build_system_prompt(self, user_text: str = "") -> str:
        """The system text for this turn (context.build: stable parts first)."""
        now = get_current_time(self.tools.day_plan.day_start.tzinfo)
        text, turns = ctxbuild.build(self.tools, now, user_text, self.messages, after_prompt=self._transport_note())
        self._earlier_days = turns[0] if turns and str(turns[0].get("content", "")).startswith(
            ctxbuild.CONTEXT_PREFIX + "Earlier days") else None
        return text

    def _view(self) -> List[Dict[str, Any]]:
        """What the model reads: the system text, a line on the earlier days, today's conversation."""
        system = self.messages[0] if self.messages and self.messages[0].get("role") == "system" else \
            {"role": "system", "content": ""}
        return [system] + ([self._earlier_days] if self._earlier_days else []) + ctxbuild.chat_turns(self.messages)

    def _tool_declarations(self) -> List[Dict[str, Any]]:
        from thirties_core.verbs import specs
        return specs.gemini_declarations()

    # ------------------------------------------------------------------------------------------------------
    # one turn
    # ------------------------------------------------------------------------------------------------------

    def respond(self, user_text: str) -> str:
        """Execute one turn: invoke model, run verb calls, return reports, finalize reply."""
        self.messages[0] = {"role": "system", "content": self.build_system_prompt(user_text)}
        logger.info("[FrontierBrain] User message: %r", user_text)
        self.messages.append({"role": "user", "content": user_text})
        turn_start = len(self.messages)
        self._turn = {"id": f"t-{uuid.uuid4().hex[:10]}", "text": user_text, "start": turn_start, "reports": [],
                      "reads": [], "feedback_sent": False}
        self.last_reports = self._turn["reports"]
        self.last_undo_ids = []

        reply = self._rounds(MAX_ROUNDS)
        if reply.strip() != QUIET:
            reply = self._retry_unreadable(reply)
            reply = self._retry_mismatch(reply)
        if not reply.strip():
            reply = self._last_resort()
        self._show_only(turn_start, reply)
        self._settle(turn_start, reply)
        logger.info("[FrontierBrain] Final reply: %r", reply)
        return reply

    # --- the model's rounds: each call it makes runs as the verb it names ---

    def _rounds(self, limit: int) -> str:
        """Model calls until it answers without calling anything: each round's calls run, and the model reads
        their reports before it writes its reply. Returns the reply (the last words it wrote)."""
        reply = ""
        for round_index in range(limit):
            response = self.inference_engine.chat(messages=self._view(), tools=self._tool_declarations())
            response = dict(response)
            content, read = self._split_read(str(response.get("content") or ""), response)
            response["content"] = content
            if read:
                response["thought_read"] = read
                self._turn["reads"].append(read)
            calls = response.get("tool_calls") or []
            self.messages.append(response)
            if content.strip():
                reply = content
            if not calls:
                return content
            for call in calls:
                self._run_call(call)
        return reply

    @staticmethod
    def _split_read(content: str, response: Dict[str, Any]) -> Tuple[str, str]:
        """A leading ``<read>...</read>`` block (the declared private block) split off, with the read; a read the
        engine returned apart from the reply (``thought``) joins it. Nothing else is touched."""
        native = str(response.get("thought") or response.get("thoughts") or "").strip()
        m = re.match(r"\s*<read>(.*?)</read>\s*", content, re.DOTALL | re.IGNORECASE)
        if m:
            return content[m.end():], (native + "\n" + m.group(1).strip()).strip()
        m = re.match(r"\s*<read>(.*)$", content, re.DOTALL | re.IGNORECASE)  # never closed: all of it is the read
        if m:
            return "", (native + "\n" + m.group(1).strip()).strip()
        return content, native

    def _verb_context(self) -> Any:
        from thirties_core.verbs import VerbContext

        assistant = getattr(self.tools, "assistant", None)
        services = getattr(self.tools, "services", None)
        return VerbContext(
            scheduler=self.tools.scheduler,
            joplin_engine=getattr(services, "joplin", None),
            writer_factory=getattr(assistant, "_writer", None),
            brain="gemini",
            turn_id=self._turn.get("id", ""),
            message=self._turn.get("text", ""),
            origin="assistant",
            on_change=self._after_write,
            plan_tools=self.tools,
            assistant_tools=assistant,
            services=services,
        )

    def _run_call(self, call: Dict[str, Any]) -> None:
        """Run exactly the verb the model called, and give it the report as the tool's result."""
        from thirties_core import verbs

        name, args = str(call.get("name") or ""), call.get("arguments", {})
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        args = dict(args) if isinstance(args, dict) else {}
        if self.tools.scheduler is None:
            report = {"ok": False, "verb": name, "error": {"code": "unsupported",
                                                           "message": "No planner database is open."},
                      "changed": [], "undo_id": None, "dry_run": False}
        else:
            report = verbs.run(name, args, self._verb_context())
        logger.info("[FrontierBrain] %s(%s) -> %s", name, args, str(report.get("summary") or report.get("error")))
        if name == "look" and report.get("ok") and (report.get("data") or {}).get("show_schedule"):
            try:
                whole = args.get("scope") == "plan"
                self.tools.execute("show_schedule", {"whole_day": whole})
            except Exception as e:  # noqa: BLE001
                logger.debug("Could not render standard schedule view: %s", e)
        self._turn["reports"].append(report)
        if name == "record" and report.get("ok"):
            self.tools.outcomes_logged += 1
        self.messages.append({"role": "tool", "tool_call_id": call.get("id", "call"), "name": name,
                              "content": _json(report), "arguments": args})

    def _after_write(self) -> None:
        """A write landed: the plan the app holds is read again (the verbs load their own), and the count the
        conversation reads moves."""
        self.tools.successful_changes += 1
        scheduler = self.tools.scheduler
        if scheduler is None:
            return
        try:
            plan, pending = scheduler.build_day_plan(self.tools.day_plan.target_date)
            self.tools.day_plan = plan
            self.tools.ambiguous_events = list(pending)
            self.tools._other_days.clear()
        except Exception as e:  # noqa: BLE001 - never costs the user their reply
            logger.warning("Couldn't refresh the plan after a change: %s", e)

    # --- asking again, once, with neutral facts ---

    CHECK_EMPTY = "Empty reply received. Write your response to the user now."
    CHECK_META = ("Your reply described the conversation, your instructions or tool results. Write only the message "
                  "the user should read.")

    def _check(self, text: str) -> None:
        self.messages.append({"role": "user", "content": self.CHECK_PREFIX + text})

    def _is_check(self, m: Dict[str, Any]) -> bool:
        return m.get("role") == "user" and str(m.get("content") or "").startswith(self.CHECK_PREFIX)

    _META_RE = re.compile(
        r"(^|\n)\s*(wait[,!.]|notice that|let'?s check|let me check|looking at the (prompt|transcript|history)|"
        r"the previous (turn|assistant)|the assistant'?s? (previous|reply|turn)|in the (prompt|transcript|history)\b)|"
        r"\b(tool results?|tool calls?|system instructions)\b|^\s*`*\s*CALL\s+[A-Za-z_]\w*|\n\s*`*\s*CALL\s+[A-Za-z_]\w*"
        r"|\(Result of [a-z_]+|for the assistant only", re.IGNORECASE)

    def _is_meta(self, text: str) -> bool:
        """The model talking about the transcript, its instructions or its tools instead of to the user (a
        reply to send back, never one to cut)."""
        return bool(self._META_RE.search(text or ""))

    def _retry_unreadable(self, reply: str) -> str:
        """An empty reply, or one that narrates the conversation, goes back once."""
        problem = "empty" if not reply.strip() else ("meta" if self._is_meta(reply) else "")
        if not problem:
            return reply
        logger.warning("[FrontierBrain] Reply was %s; asking again: %r", problem, reply[:300])
        self._check(self.CHECK_EMPTY if problem == "empty" else self.CHECK_META)
        return self._rounds(RETRY_ROUNDS)

    # a reply that says a change was made
    _CLAIM_RE = re.compile(
        r"\b(moved|added|put|placed|scheduled|removed|took|taken|marked|ticked|unticked|checked off|logged|"
        r"recorded|renamed|changed|updated|pushed|shifted|swapped|cleared|skipped|saved|pinned|unpinned|reworded|"
        r"split|archived|dropped|rescheduled|set)\b", re.IGNORECASE)
    # a sentence that offers, asks, or says it did not (it is no claim of a change)
    _NOT_A_CLAIM_RE = re.compile(
        r"\b(could|can|should|would|shall|might|may|will|ll|going|gonna|let|want|wants|like|if|unless|n't|not|never|"
        r"couldn|didn|won|unable|cannot|can't|nothing|none|no one|nobody|still|once)\b|\?\s*$", re.IGNORECASE)

    def _write_reports(self) -> List[Dict[str, Any]]:
        """This turn's writes that really landed."""
        return [r for r in self._turn.get("reports", [])
                if r.get("ok") and not r.get("dry_run") and r.get("undo_id") and r.get("verb") != "undo"]

    def _claims_outcome(self, text: str) -> bool:
        """Check whether a sentence asserts an item was marked done or finished."""
        _OUTCOME_RE = re.compile(r"\b(marked|logged|recorded|ticked)\b", re.IGNORECASE)
        _DONE_RE = re.compile(r"\b(done|finished|complete)\b", re.IGNORECASE)
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
            if (_OUTCOME_RE.search(sentence) or "as finished" in sentence.lower()) and \
               _DONE_RE.search(sentence) and \
               not self._NOT_A_CLAIM_RE.search(sentence) and \
               "n't" not in sentence.lower():
                return True
        return False

    def _titles_on_plan(self) -> List[str]:
        plan = getattr(self.tools, "day_plan", None)
        spans = getattr(plan, "spans", []) if plan is not None else []
        return [s.title for s in spans if getattr(s, "title", "")]

    @staticmethod
    def _names(text: str, title: str) -> bool:
        return bool(title.strip()) and bool(re.search(rf"(?<![\w'’]){re.escape(title.strip())}(?![\w'’])", text,
                                                      re.IGNORECASE))

    @staticmethod
    def _loosely_names(text: str, title: str) -> bool:
        """The reply names an item: its whole title, or one of its longer words."""
        low = text.lower()
        if title.strip().lower() in low:
            return True
        return any(w in low for w in re.findall(r"[a-z]{5,}", title.lower()))

    def _unbacked_claims(self, reply: str) -> List[str]:
        """What the reply says was changed that no tool report shows ("Water garden was moved"). Only
        the model's own words are read here, and only to hand back to it what the reports say."""
        reports = self._write_reports()
        changed_titles = {str(c.get("title") or "").strip().lower() for r in reports for c in r.get("changed", [])}
        any_write = bool(reports) or any(r.get("changed") for r in reports)
        titles = sorted({*self._titles_on_plan(), *[t for t in changed_titles if t]}, key=len, reverse=True)
        out: List[str] = []
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", reply or ""):
            m = self._CLAIM_RE.search(sentence)
            if m is None or self._NOT_A_CLAIM_RE.search(sentence):
                continue
            named = [t for t in titles if self._names(sentence, t)]
            if named:
                if not any(t.strip().lower() in changed_titles for t in named):
                    out += [f"{t} was {m.group(1).lower()}" for t in named]
            elif not any_write:
                out.append(f"something was {m.group(1).lower()}")
        return list(dict.fromkeys(out))[:3]

    def _unmentioned_leftovers(self, reply: str) -> List[str]:
        """Unmentioned clashes and broken facts (model chooses next step)."""
        notes: List[str] = []
        by_id: Dict[str, str] = {}
        for r in self._write_reports():
            for c in r.get("changed", []):
                by_id[str(c.get("id"))] = str(c.get("title") or "")
        plan = getattr(self.tools, "day_plan", None)
        for s in (getattr(plan, "spans", []) if plan is not None else []):
            by_id.setdefault(f"p:{s.id}", s.title)
        for r in self._write_reports():
            for c in r.get("conflicts_left") or []:
                titles = [t for t in (c.get("titles") or []) if t] or [by_id.get(i, i) for i in c.get("ids", [])]
                if titles and not all(self._loosely_names(reply, t) for t in titles):
                    notes.append(f"a clash is left between {' and '.join(titles)}"
                                 + (f" at {c['at']}" if c.get("at") else ""))
            for f in r.get("facts_broken") or []:
                title = by_id.get(str(f.get("id")), str(f.get("id") or ""))
                if title and not self._loosely_names(reply, title):
                    notes.append(f"{title} breaks a fact that was stored for it ({f.get('fact')})")
        return list(dict.fromkeys(notes))[:3]

    def _retry_mismatch(self, reply: str) -> str:
        """One neutral send-back when the reply and the reports disagree. The model decides what to do; nothing
        in its reply is cut or replaced."""
        if self._turn.get("feedback_sent") or not reply.strip():
            return reply
        unbacked = self._unbacked_claims(reply)
        left = self._unmentioned_leftovers(reply)
        if not (unbacked or left):
            return reply
        self._turn["feedback_sent"] = True
        logger.warning("[FrontierBrain] Reply and reports disagree (%s / %s): %r", unbacked, left, reply[:200])
        said = []
        if unbacked:
            said.append("Your reply says " + "; ".join(unbacked) + ", but no tool report shows that change.")
        if left:
            said.append("A report from this turn shows " + "; ".join(left) + ", which your reply doesn't mention.")
        self._check(" ".join(said))
        fresh = self._rounds(RETRY_ROUNDS)
        if fresh.strip() and (fresh.strip() == QUIET or not self._is_meta(fresh)):
            return fresh
        return reply

    def _last_resort(self) -> str:
        """Last-resort reply after two empty rounds (echo summaries or prompt retry)."""
        said = [str(r.get("summary") or "").strip() for r in self._write_reports() if r.get("summary")]
        if said:
            return "This went through:\n" + "\n".join(f"- {s}" for s in said)
        return "No reply came back from the assistant. Please try again."

    # ------------------------------------------------------------------------------------------------------
    # what the user sees, and what the model keeps
    # ------------------------------------------------------------------------------------------------------

    def _show_only(self, turn_start: int, reply: str) -> None:
        """A turn can take several rounds (calls, a retry); the model keeps them all as context, but the user
        sees one message: the final reply."""
        rounds = [m for m in self.messages[turn_start:] if m.get("role") == "assistant"]
        for m in rounds:
            m["hidden"] = True
        final = next((m for m in reversed(rounds) if str(m.get("content", "")).strip() == reply.strip()), None)
        if final is not None:
            final.pop("hidden", None)
        else:  # the reply came from outside the model's own words: show it, and don't feed it back as said twice
            self.messages.append({"role": "assistant", "content": reply, "display_only": True})

    def _settle(self, turn_start: int, reply: str) -> None:
        """After the turn: drafts and checks are spent (later turns see the final reply only), the final
        message carries the turn's undo ids and the model's reading of the situation."""
        for m in self.messages[turn_start:]:
            if m.get("role") == "assistant" and m.get("hidden"):
                if m.get("tool_calls"):
                    m["content"] = ""  # the calls stay (their reports answer them); the draft's words go
                else:
                    m["spent"] = True
            elif self._is_check(m):
                m["spent"] = True
        for m in self.messages[:turn_start]:  # a check placed before the message is spent too
            if self._is_check(m):
                m["spent"] = True
        final = next((m for m in reversed(self.messages[turn_start:])
                      if m.get("role") == "assistant" and not m.get("hidden")), None)
        self.last_undo_ids = self._undo_ids()
        if final is None:
            return
        reads = [r for r in self._turn.get("reads", []) if r]
        if reads and not final.get("thought_read"):
            final["thought_read"] = "\n---\n".join(reads)
        if self.last_undo_ids:
            final["undo_ids"] = list(self.last_undo_ids)

    def _undo_ids(self) -> List[str]:
        """The undo ids of this turn's real writes that are still standing (a call taken back in the same turn
        is not offered again)."""
        ids = list(dict.fromkeys(r["undo_id"] for r in self._write_reports() if r.get("changed")))
        if not ids or self.tools.scheduler is None:
            return ids
        try:
            marks = ",".join("?" for _ in ids)
            with self.tools.scheduler.state_db._get_connection() as conn:
                gone = {row["undo_id"] for row in conn.execute(
                    f"SELECT undo_id FROM verb_calls WHERE undo_id IN ({marks}) AND undone_by IS NOT NULL", ids)}
            return [i for i in ids if i not in gone]
        except Exception as e:  # noqa: BLE001
            logger.debug("Couldn't check which changes were taken back: %s", e)
            return ids
