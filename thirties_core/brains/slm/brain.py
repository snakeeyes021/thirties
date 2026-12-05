"""SLM brain: Design C lenses pipeline (READ → LENSES → DECIDE → EMIT → SAY).

SlmBrain delegates every turn to pipeline.run_turn().  No regex shortcuts,
no Python placement, no auto-retry loops.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from thirties_core.brains.slm.runtime import SlmUnavailable

logger = logging.getLogger(__name__)

brain_name = "slm"


class SlmBrain:
    """On-device brain using the Design C lenses pipeline."""

    brain_name = "slm"

    def __init__(
        self,
        tools: Any,
        tasks: Optional[List[Any]] = None,
        config: Any = None,
        runtime: Any = None,
    ) -> None:
        self.tools = tools
        self.tasks = list(tasks or [])
        self.config = config
        self._runtime = runtime
        self._sessions: Dict[str, Any] = {}
        self.messages: List[Dict[str, Any]] = []
        self.reset()
        try:
            from thirties_core.occasion_helper import offer
            offer(tools, self.ask_json)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Brain protocol
    # ------------------------------------------------------------------

    def reset(self) -> None:
        self.messages = [
            {"role": "system", "content": "(SlmBrain: Design C lenses pipeline)"}
        ]
        for session in self._sessions.values():
            try:
                session.close()
            except Exception:
                pass
        self._sessions = {}

    def warm(self) -> None:
        """Pre-warm the read, decide, and say sessions."""
        from thirties_core.brains.slm.lenses import READ_SYSTEM, DECIDE_SYSTEM, SAY_SYSTEM
        from thirties_core.brains.slm.pipeline import _get_session
        try:
            rt = self.runtime
            _get_session(rt, self._sessions, "read", READ_SYSTEM, kind="read").warm()
            _get_session(rt, self._sessions, "decide", DECIDE_SYSTEM, kind="decide").warm()
            _get_session(rt, self._sessions, "say", SAY_SYSTEM, kind="say").warm()
        except SlmUnavailable:
            pass
        except Exception as e:
            logger.debug("[SlmBrain] warm failed: %s", e)

    def respond(self, user_text: str) -> str:
        self.messages.append({"role": "user", "content": user_text})
        try:
            from thirties_core.brains.slm.pipeline import run_turn
            from thirties_core.brains.slm.compact import build as build_ctx
            from thirties_core.brains.context import gather

            now = self._now()
            gathered = gather(self.tools, now, user_text, self.messages)
            ctx = build_ctx(gathered, self.messages)
            verb_ctx = self._verb_context(user_text)
            result = run_turn(self.runtime, self._sessions, ctx, user_text, verb_ctx)
        except SlmUnavailable as e:
            reply = (
                f"Gemma can't run yet: {e} "
                "Until then, open Preferences → Assistant to set it up."
            )
            self.messages.append({"role": "assistant", "content": reply})
            return reply
        except Exception as e:
            logger.exception("[SlmBrain] pipeline failed for %r", user_text[:100])
            reply = (
                "Sorry, something went wrong on my side. "
                "If that keeps happening, let me know."
            )
            self.messages.append({"role": "assistant", "content": reply})
            return reply

        reply = result.reply
        self.messages.append({
            "role": "assistant",
            "content": reply,
            "slm_trace": result.trace,
        })
        return reply

    def ask_json(self, system: str, user: str) -> Optional[Dict[str, Any]]:
        """Single JSON call via runtime.json_call (used by occasion_helper and list_sorter)."""
        try:
            from thirties_core.occasion_helper import SCHEMA, first_json
            return first_json(self.runtime.json_call(system, user, SCHEMA))
        except Exception as e:
            logger.info("[SlmBrain] ask_json failed: %s", e)
            return None

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    @property
    def runtime(self) -> Any:
        if self._runtime is None:
            from thirties_core.brains.slm.catalog import load_runtime
            self._runtime = load_runtime(self.config)
        return self._runtime

    def _now(self) -> Any:
        from thirties_core.astronomy import get_current_time
        plan = getattr(self.tools, "day_plan", None)
        tz = getattr(plan, "day_start", None)
        if tz is not None:
            tz = tz.tzinfo
        return get_current_time(tz)

    def _verb_context(self, message: str) -> Any:
        from thirties_core.verbs.envelope import VerbContext
        assistant = getattr(self.tools, "assistant", None)
        services = getattr(self.tools, "services", None)
        return VerbContext(
            scheduler=self.tools.scheduler,
            joplin_engine=getattr(services, "joplin", None),
            writer_factory=getattr(assistant, "_writer", None),
            brain="gemma",
            turn_id="",
            message=message,
            origin="assistant",
            on_change=self._after_write,
            plan_tools=self.tools,
            assistant_tools=assistant,
            services=services,
        )

    def _after_write(self) -> None:
        self.tools.successful_changes += 1
        scheduler = self.tools.scheduler
        if scheduler is None:
            return
        try:
            plan, pending = scheduler.build_day_plan(self.tools.day_plan.target_date)
            self.tools.day_plan = plan
            self.tools.ambiguous_events = list(pending)
            self.tools._other_days.clear()
        except Exception as e:
            logger.warning("Couldn't refresh the plan after a change: %s", e)
