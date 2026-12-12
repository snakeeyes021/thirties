"""Headless Telegram Bot Bridge for Thirties.

Enables two-way conversational planning with Gemini 3.8 Flash via Telegram
and proactive lock-screen push notifications ("buzzes") at 30-minute block transitions.

Uses zero external dependencies (pure Python standard library urllib.request).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import logging
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from thirties_core.brains import BRAINS
from thirties_core.astronomy import get_diurnal_date
from thirties_core.config import ThirtiesConfig, load_config
from thirties_core.astronomy import get_current_time
from thirties_core.backlog import load_backlog
from thirties_core.conversation import ConversationManager
from thirties_core.inference import InferenceEngine, get_inference_engine
from thirties_core.joplin_engine import JoplinEngine
from thirties_core.clock import format_clock, format_duration
from thirties_core.models import SpanCategory, ThirtyBlock
from thirties_core.scheduler import DeterministicScheduler
from thirties_core.sync_engine import SyncEngine

logger = logging.getLogger(__name__)


_CODE_RE = re.compile(r"(`[^`\n]+`)")
_BOLD2_RE = re.compile(r"\*\*(\S(?:.*?\S)?)\*\*")
_BOLD_RE = re.compile(r"(?<![\w*])\*(\S(?:[^*\n]*?\S)?)\*(?![\w*])")
_ITALIC_RE = re.compile(r"(?<![\w_])_(\S(?:[^_\n]*?\S)?)_(?![\w_])")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")


def telegram_html(text: str) -> str:
    """Our light markdown (*bold*, **bold**, _italic_, `code`, [links](…)) as Telegram HTML, with everything else
    escaped. Telegram's own Markdown read the underscore in "photo_sorter" as italics (T3, 10-28 13:02); here an
    underscore inside a word is just a character, as in CommonMark, and <, > and & can't break the message."""
    out = []
    for part in _CODE_RE.split(text or ""):
        if len(part) > 2 and part.startswith("`") and part.endswith("`"):
            out.append("<code>" + html.escape(part[1:-1], quote=False) + "</code>")
            continue
        s = html.escape(part, quote=False)
        s = _LINK_RE.sub(lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>', s)
        s = _BOLD2_RE.sub(r"<b>\1</b>", s)
        s = _BOLD_RE.sub(r"<b>\1</b>", s)
        s = _ITALIC_RE.sub(r"<i>\1</i>", s)
        out.append(s)
    return "".join(out)



THUMBS_UP = {"👍", "👍🏻", "👍🏼", "👍🏽", "👍🏾", "👍🏿"}
YES_TARGETS_KEY = "telegram_yes_targets"  # [[chat_id, message_id], ...]: messages a 👍 answers with "yes"
OFFSET_KEY = "telegram_offset"  # this device's: the next update to read, per bot ("telegram_offset:<bot id>")
UNSENT_KEY = "telegram_unsent"  # this device's: replies that never got through, kept across a restart
# Where the day stands is one tap away in Telegram's menu. No keyboard is ever kept under the chat: a phone that
# still shows one from an earlier version has it taken away once (remove_old_keyboard).
KEYBOARD_REMOVED_KEY = "telegram_keyboard_removed"  # per bot: the chat ids whose keyboard was taken away
REMOVE_KEYBOARD = {"remove_keyboard": True}
MENU_COMMANDS = [
    {"command": "now", "description": "What's next"},
    {"command": "day", "description": "Today's schedule"},
    {"command": "new", "description": "Start a new conversation"},
    {"command": "sync", "description": "Sync now"},
    {"command": "status", "description": "How Thirties is set up"},
    {"command": "help", "description": "What I can do"},
]
AGENT_UNDO_MENU = {"command": "agent_undo", "description": "Undo the last change"}
# One plain line for each command in the menu, as /help says it.
HELP_LINES = {
    "now": "What's on now and what comes next.",
    "day": "Today's schedule.",
    "new": "Start a new conversation. The desktop app continues the same one.",
    "sync": "Sync with your notes now.",
    "status": "How Thirties is set up.",
    "help": "Shows these commands.",
    "agent_undo": "Undo the last change.",
}


def help_text(include_undo: bool = False) -> str:
    """The /help text: each menu command on its own line with a plain description, then how to just write to me."""
    commands = list(MENU_COMMANDS) + ([AGENT_UNDO_MENU] if include_undo else [])
    lines = [f"/{c['command']}: {HELP_LINES.get(c['command'], c['description'])}" for c in commands]
    return ("Commands:\n" + "\n".join(lines)
            + "\n\nOr just write to me, as in \"Plan my evening after 7\" or \"Move the workout to 3:30\".")


def is_button(text: str) -> bool:
    """The words "What's next" typed as they are (or sent by an old keyboard button): answered like /now, at once,
    by Python."""
    return (text or "").strip().rstrip("?!. ").lower().replace("’", "'") in ("what's next", "whats next")


def _answered_at_once(text: str) -> bool:
    """A command or the button: answered by itself, never waited on as part of a burst."""
    return text.strip().startswith("/") or is_button(text)


# copy-madlibs T3-047
EDIT_NOTICE = "That edit came after my reply, so I left it alone: send the change as a new message."


def plain_text(text: str) -> str:
    """What a message says, without its formatting: the words Telegram shows, as the app's chat keeps them."""
    return html.unescape(re.sub(r"<[^>]+>", "", telegram_html(plain_lists(text))))


def plain_lists(text: str) -> str:
    """Lists in Telegram are one item per line, with no "- " bullets (11-05, the user's firm preference), the same
    as the app's chat (messages.plain_lines). Code blocks are left as they are."""
    from thirties_core.messages import plain_lines
    return plain_lines(str(text))

def _one_slip(x: str, y: str) -> bool:
    """At most one slip of the keyboard between two words: a letter added or dropped, two swapped, or a letter
    changed in a longer word (in a short one that's often another word: "done" and "gone")."""
    if x == y:
        return True
    if abs(len(x) - len(y)) > 1:
        return False
    if len(x) == len(y):
        diff = [i for i in range(len(x)) if x[i] != y[i]]
        return (len(diff) == 1 and len(x) >= 5) or (len(diff) == 2 and diff[1] == diff[0] + 1
                                  and x[diff[0]] == y[diff[1]] and x[diff[1]] == y[diff[0]])
    short, long_ = (x, y) if len(x) < len(y) else (y, x)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def _typo_fix(before: str, after: str) -> bool:
    """An edit that only fixes typing slips: the same words in the same order, each at most one slip from what it
    was, and the same numbers ("tomatos" to "tomatoes"; never "at 5" to "at 6", "Tuesday" to "Thursday" or an
    added "don't")."""
    a, b = before.lower().split(), after.lower().split()
    if len(a) != len(b) or re.findall(r"\d+", before) != re.findall(r"\d+", after):
        return False
    return all(_one_slip(x, y) for x, y in zip(a, b))


def _retry_after(error) -> float:
    """How long a 429 says to wait: its retry_after, else its Retry-After header, else a few seconds."""
    try:
        body = json.loads(error.read().decode("utf-8") or "{}") if error.fp is not None else {}
        value = (body.get("parameters") or {}).get("retry_after")
        if value is not None:
            return float(value)
    except Exception:
        pass
    try:
        return float((error.headers or {}).get("Retry-After") or 5)
    except (TypeError, ValueError):
        return 5.0


class TelegramClient:
    """Minimal, dependency-free Telegram Bot API client using urllib.request."""

    def __init__(self, bot_token: str, base_url: str = "https://api.telegram.org") -> None:
        self.bot_token = bot_token.strip()
        self.api_url = f"{base_url.rstrip('/')}/bot{self.bot_token}"
        self.undelivered: List[tuple] = []  # (chat_id, text, when, expires, parse_mode) that never got through
        self.sent_ids: List[tuple] = []  # (chat_id, message_id) of what was sent, newest last (reactions)
        self.on_undelivered: Optional[Callable[[List[tuple]], None]] = None  # told whenever `undelivered` changes
        self.recent: Dict[tuple, float] = {}  # (chat_id, text) -> when it last went out (or very likely did)
        self.on_late: Optional[Callable[[Any, str], None]] = None  # a kept message got through after all
        self.on_dropped: Optional[Callable[[Any, str], None]] = None  # a kept notice was dropped as stale
        self.hold_until = 0.0  # Telegram asked us to wait (HTTP 429) until then

    def _undelivered_changed(self) -> None:
        if self.on_undelivered is not None:
            try:
                self.on_undelivered(list(self.undelivered))
            except Exception as e:
                logger.warning("Couldn't keep the unsent Telegram messages: %s", e)

    def _request(self, method: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 30.0) -> Dict[str, Any]:
        url = f"{self.api_url}/{method}"
        headers = {"User-Agent": "Thirties-Telegram-Bridge/1.0"}
        data = None

        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload else "GET")
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            return json.loads(body)

    def get_me(self) -> Dict[str, Any]:
        """Verify bot token and return bot information."""
        res = self._request("getMe", timeout=10.0)
        if not res.get("ok"):
            raise ValueError(f"Telegram getMe failed: {res}")
        return res.get("result", {})

    def get_updates(self, offset: Optional[int] = None, timeout: int = 25) -> List[Dict[str, Any]]:
        """Fetch new updates via long-polling."""
        payload: Dict[str, Any] = {"timeout": timeout,
                                   # a 👍 on the morning proposal answers it (11-05)
                                   "allowed_updates": ["message", "edited_message", "message_reaction"]}
        if offset is not None:
            payload["offset"] = offset
        try:
            res = self._request("getUpdates", payload, timeout=timeout + 10.0)
            if res.get("ok"):
                return res.get("result", [])
            logger.warning("Telegram getUpdates returned not ok: %s", res)
            return []
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            logger.debug("getUpdates network or timeout exception: %s", e)
            return []

    def set_my_commands(self, commands: List[Dict[str, str]]) -> bool:
        """The commands shown in Telegram's menu (setMyCommands)."""
        try:
            res = self._request("setMyCommands", {"commands": commands}, timeout=10.0)
            return bool(res.get("ok"))
        except Exception as e:
            logger.warning("Couldn't put the commands in Telegram's menu: %s", e)
            return False

    def send_chat_action(self, chat_id: int | str, action: str = "typing") -> bool:
        """Send chat action (e.g. typing) to indicate work in progress."""
        try:
            res = self._request("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=10.0)
            return bool(res.get("ok"))
        except Exception as e:
            logger.debug("Failed to send chat action: %s", e)
            return False

    RETRY_WAITS = (2.0, 5.0)  # seconds between attempts when a send provably never reached Telegram
    UNDELIVERED_HOURS = 3
    RETRY_AFTER_MAX = 60.0  # a 429's wait, honoured in place up to this long; a longer one holds sends until then
    SAME_TEXT_MINUTES = 10  # what went out isn't sent again from the queue within this long

    def send_message(
        self,
        chat_id: int | str,
        text: str,
        parse_mode: Optional[str] = "Markdown",
        expires: Optional[datetime] = None,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Send a text message, splitting into <= 4000 char chunks. "Markdown" means our light markdown, sent as
        Telegram HTML (telegram_html); if Telegram can't read that, the text goes plain. A send the network drops is
        tried again; one that still fails is kept in `undelivered`, and the bridge sends it once Telegram answers
        again (a reply reached the app but not the phone, 10-24 9:18), unless it ``expires`` first. ``reply_markup``
        goes with the message only when given (the one-time removal of an old keyboard); nothing else carries one."""
        success = True
        text = plain_lists(text)
        for chunk in self._chunk_text(text, max_len=4000):
            sent = self._send_chunk(chat_id, chunk, parse_mode, reply_markup=reply_markup)
            if sent is False:
                logger.error("Telegram never got a message (kept to send later): %r", chunk[:120])
                kept = (chat_id, chunk, time.time(), expires.timestamp() if expires is not None else None, parse_mode)
                self.undelivered.append(kept + (reply_markup,) if reply_markup else kept)
                self._undelivered_changed()
            success = success and bool(sent)
        return success

    def _send_chunk(self, chat_id: int | str, chunk: str, parse_mode: Optional[str],
                    key: Optional[str] = None, reply_markup: Optional[Dict[str, Any]] = None) -> Optional[bool]:
        """True when sent (or very likely sent); False when it provably never reached Telegram (worth sending
        later); None when refused. ``key``: the text it's remembered by (the queue's own words, without its
        "sent late" note).

        Only a send that never reached Telegram is tried again: it couldn't connect, or the connection broke while
        the request was going out, or Telegram answered with a server error. Once the request is out, a missing
        answer (a read timeout) almost always means Telegram got it, so it counts as sent and is never sent again:
        sending it again is how one message arrived dozens of times. A "too many requests" (429) is waited out once,
        as Telegram says."""
        if time.time() < self.hold_until:
            return False  # Telegram asked us to wait: kept, and sent once the wait is over
        payload: Dict[str, Any] = {"chat_id": chat_id, "text": chunk}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if parse_mode == "Markdown":
            payload["text"], payload["parse_mode"] = telegram_html(chunk), "HTML"
        elif parse_mode:
            payload["parse_mode"] = parse_mode
        retries, waited = 0, False
        while True:
            try:
                res = self._request("sendMessage", payload, timeout=15.0)
                if res.get("ok"):
                    mid = (res.get("result") or {}).get("message_id")
                    if mid is not None:
                        self.sent_ids.append((chat_id, mid))
                    self._went_out(chat_id, key or chunk)
                    return True
                raise urllib.error.HTTPError(url="", code=400, msg="Telegram API error", hdrs={}, fp=None)  # type: ignore
            except urllib.error.HTTPError as e:
                if e.code == 400 and "parse_mode" in payload:  # formatting Telegram can't read: send it plain
                    logger.debug("Failed sending formatted message (%s), retrying plain text", e)
                    payload.pop("parse_mode")
                    payload["text"] = chunk
                    continue
                if e.code == 429:
                    wait = _retry_after(e)
                    if waited or wait > self.RETRY_AFTER_MAX:
                        self.hold_until = time.time() + wait
                        logger.warning("Telegram asked to wait %ss before sending more; holding sends", wait)
                        return False
                    logger.warning("Telegram asked to wait %ss (429); waiting once", wait)
                    waited = True
                    time.sleep(wait)
                    continue
                if e.code < 500:
                    logger.error("Telegram refused a message: %s", e)
                    return None
                logger.warning("Telegram couldn't take a message (%s), attempt %d", e, retries + 1)
            except urllib.error.URLError as e:  # couldn't connect or send it: it never reached Telegram
                logger.warning("Telegram send didn't go out (%s), attempt %d", e.reason, retries + 1)
            except Exception as e:  # out, and no answer (a read timeout, a connection dropped while waiting)
                logger.warning("Telegram didn't confirm a message (%s): counted as sent, not sent again", e)
                self._went_out(chat_id, key or chunk)
                return True
            if retries >= len(self.RETRY_WAITS):
                return False
            time.sleep(self.RETRY_WAITS[retries])
            retries += 1

    def _went_out(self, chat_id: int | str, text: str) -> None:
        now = time.time()
        self.recent = {k: t for k, t in self.recent.items() if now - t < self.SAME_TEXT_MINUTES * 60}
        self.recent[(str(chat_id), text)] = now

    def _just_sent(self, chat_id: int | str, text: str) -> bool:
        t = self.recent.get((str(chat_id), text))
        return t is not None and time.time() - t < self.SAME_TEXT_MINUTES * 60

    def flush_undelivered(self) -> None:
        """Send what earlier failed, oldest first, marked as late; stop at the first that fails again. A notice
        past its moment is dropped, never sent stale (C3, 10-26 10:03: "(Sent late…) 🔔 9:30: Shower", 33 minutes
        late), and anything older than a few hours is dropped too (the app's chat has it)."""
        now = time.time()
        before = len(self.undelivered)
        kept = [u for u in self.undelivered if now - u[2] < self.UNDELIVERED_HOURS * 3600
                and (len(u) < 4 or u[3] is None or now < u[3])]
        for u in self.undelivered:
            if u not in kept and self.on_dropped is not None:
                self.on_dropped(u[0], u[1])
        self.undelivered = kept
        if len(self.undelivered) != before:
            self._undelivered_changed()
        while self.undelivered:
            chat_id, chunk = self.undelivered[0][:2]
            mode = self.undelivered[0][4] if len(self.undelivered[0]) > 4 else None
            markup = self.undelivered[0][5] if len(self.undelivered[0]) > 5 else None
            if self._just_sent(chat_id, chunk):  # the same words went out minutes ago: never twice
                logger.info("Dropped a queued message to Telegram that already went out: %r", chunk[:80])
            elif self._send_chunk(chat_id, "(Sent late: the first try didn't get through.)\n\n" + chunk, mode,
                                  key=chunk, reply_markup=markup) is False:
                return
            elif self.on_late is not None:
                self.on_late(chat_id, chunk)
            self.undelivered.pop(0)
            self._undelivered_changed()

    @staticmethod
    def _chunk_text(text: str, max_len: int = 4000) -> List[str]:
        """A message too long for one Telegram message, as several: cut where a paragraph ends if one fits, else
        where a line ends, else between words. Never inside a word (only a single word longer than a whole message
        is ever split), and nothing is dropped: the pieces joined are the message."""
        if len(text) <= max_len:
            return [text]

        def units(block: str, level: int) -> List[str]:
            if len(block) <= max_len:
                return [block]
            if level >= 3:  # one word longer than a whole message
                return [block[i:i + max_len] for i in range(0, len(block), max_len)]
            cut = (r"(?<=\n\n)", r"(?<=\n)", r"(?<=\s)")[level]  # after a paragraph, a line, a word
            out: List[str] = []
            for piece in (p for p in re.split(cut, block) if p):
                out += units(piece, level + 1)
            return out

        chunks: List[str] = []
        current = ""
        for unit in units(text, 0):
            if current and len(current) + len(unit) > max_len:
                chunks.append(current)
                current = ""
            current += unit
        if current:
            chunks.append(current)
        return [c for c in chunks if c.strip()]


def pair_by_code(client: TelegramClient, code: str, timeout: float = 300.0,
                 cancel: Optional[threading.Event] = None) -> Optional[Dict[str, Any]]:
    """Wait for someone to send the bot this one-time code; returns their chat ({"id", "name"}) or None.

    The code proves the chat belongs to the person at the computer, so the pairing can be
    saved for good (unlike binding whichever chat writes first).
    """
    deadline = time.time() + timeout
    offset: Optional[int] = None
    code = code.strip()
    while time.time() < deadline and not (cancel is not None and cancel.is_set()):
        for u in client.get_updates(offset=offset, timeout=5):
            offset = u.get("update_id", 0) + 1
            msg = u.get("message") or {}
            words = (msg.get("text") or "").replace("/start", " ").split()
            if code in words:
                chat = msg.get("chat", {})
                client.get_updates(offset=offset, timeout=0)  # mark it read
                name = chat.get("first_name") or chat.get("username") or str(chat.get("id"))
                client.send_message(chat["id"], f"✅ Linked to Thirties. Hi {name}! You can plan here now; "
                                                f"send /help to see what I can do.", parse_mode=None)
                return {"id": chat["id"], "name": name}
    return None


class ThirtiesTelegramBridge:
    """Headless daemon bridging Telegram to Thirties ConversationManager and Proactive Transitions."""

    def __init__(
        self,
        config: Optional[ThirtiesConfig] = None,
        scheduler: Optional[DeterministicScheduler] = None,
        joplin_engine: Optional[JoplinEngine] = None,
        inference_engine: Optional[InferenceEngine] = None,
        sync_engine: Optional[SyncEngine] = None,
        service: Any = None,
    ) -> None:
        """With ``service`` (the app's BackgroundService), the bridge shares its day and conversation."""
        self.service = service
        if service is not None:
            config, scheduler, joplin_engine = service.config, service.scheduler, service.joplin_engine
            inference_engine, sync_engine = service.inference_engine, service.sync_engine
        self.config = config or load_config()
        self.bot_token = self.config.telegram.bot_token.strip()
        if not self.bot_token:
            raise ValueError("No Telegram bot token: set one up in Preferences → Phone.")

        self.client = TelegramClient(self.bot_token)
        self._menu_set = False
        self._menu_has_undo: Optional[bool] = None
        self.scheduler = scheduler or DeterministicScheduler(self.config)
        self.joplin_engine = joplin_engine or JoplinEngine(self.config)
        self.inference_engine = inference_engine or get_inference_engine(self.config)
        self.sync_engine = sync_engine or SyncEngine(
            config=self.config,
            state_db=self.scheduler.state_db,
            joplin_engine=self.joplin_engine,
        )

        self.allowed_chat_ids: Set[int] = set(self.config.telegram.allowed_chat_ids)
        self.active_chats: Set[int] = set(self.allowed_chat_ids)
        self._bot_id = self.bot_token.split(":", 1)[0]
        self._answered: Dict[Tuple[int, int], str] = {}  # (chat, message id) -> its text, for the last few messages
        self._restore_unsent()
        self.client.on_undelivered = self._save_unsent
        self.client.on_late, self.client.on_dropped = self._delivered_late, self._dropped
        self._marked: Set[str] = set()  # replies kept as not delivered, still queued for the phone
        self.current_date: date = self._get_active_diurnal_date()
        self._own_manager: Optional[ConversationManager] = None
        self.running = False

        if service is None:
            self.backlog_tasks, self.active_notes = load_backlog(self.config, self.joplin_engine, self.scheduler)
            day_plan, ambiguous = self.scheduler.build_day_plan(self.current_date)
            self._own_manager = ConversationManager(
                day_plan=day_plan,
                tasks=self.backlog_tasks,
                ambiguous_events=ambiguous,
                scheduler=self.scheduler,
                joplin_engine=self.joplin_engine,
                inference_engine=self.inference_engine,
                active_notes=self.active_notes,
            )

    @property
    def conv_manager(self) -> ConversationManager:
        return self.service.manager() if self.service is not None else self._own_manager

    @conv_manager.setter
    def conv_manager(self, value: ConversationManager) -> None:
        self._own_manager = value

    def _get_active_diurnal_date(self) -> date:
        gen = self.config.general
        return get_diurnal_date(
            lat=gen.latitude,
            lon=gen.longitude,
            tz_name=gen.timezone,
        )

    def _get_current_time(self) -> datetime:
        tz = None
        if self.conv_manager and self.conv_manager.day_plan and self.conv_manager.day_plan.sunrise:
            tz = self.conv_manager.day_plan.sunrise.tzinfo
        return get_current_time(tz)

    def _get_current_block(self) -> Optional[ThirtyBlock]:
        blocks = self.conv_manager.day_plan.blocks
        if not blocks:
            return None
        now = self._get_current_time()
        first_tz = blocks[0].start_dt.tzinfo
        if first_tz is not None and now.tzinfo is None:
            now = now.replace(tzinfo=first_tz)
        elif first_tz is None and now.tzinfo is not None:
            now = now.replace(tzinfo=None)
        return next((b for b in blocks if b.start_dt <= now < b.end_dt), None)

    def _check_and_refresh_date(self) -> None:
        if self.service is not None:
            return  # the service follows the day
        today = self._get_active_diurnal_date()
        if today != self.current_date:
            logger.info("Diurnal date rolled over from %s to %s. Reloading day plan.", self.current_date, today)
            self.current_date = today
            self.backlog_tasks, self.active_notes = load_backlog(self.config, self.joplin_engine, self.scheduler)
            plan, ambiguous = self.scheduler.build_day_plan(today)
            self._own_manager = ConversationManager(
                day_plan=plan,
                tasks=self.backlog_tasks,
                ambiguous_events=ambiguous,
                scheduler=self.scheduler,
                joplin_engine=self.joplin_engine,
                inference_engine=self.inference_engine,
                active_notes=self.active_notes,
            )

    def handle_message(self, chat_id: int, text: str, earlier: Sequence[str] = ()) -> None:
        """Process incoming message from a chat. ``earlier`` are messages of the same burst that came before it:
        they're answered together, in one reply (A8)."""
        text = text.strip()

        if not self.allowed_chat_ids:
            self.client.send_message(chat_id, "This bot isn't linked to Thirties yet. In the Thirties app, open "
                                     "Preferences → Phone and follow the steps there.", parse_mode=None)
            return

        # Authorization check
        if chat_id not in self.allowed_chat_ids:
            logger.warning("Unauthorized access attempt from chat_id %s", chat_id)
            self.client.send_message(
                chat_id,
                f"⛔ *Unauthorized*\n\nThis Thirties bot instance is private.\nYour Chat ID: `{chat_id}`",
                parse_mode="Markdown",
            )
            return

        self.active_chats.add(chat_id)
        self._check_and_refresh_date()
        self.conv_manager.refresh()

        if is_button(text):  # the "What's next" button: like /now, kept as the words tapped
            reply, _ = self._cmd_now(chat_id)
            sent = self.client.send_message(chat_id, reply, parse_mode="Markdown")
            self._record(text, reply, delivered=sent)
            return

        # Command Dispatch
        if text.startswith("/"):
            parts = text.split(maxsplit=1)
            cmd = parts[0].lower().split("@")[0]
            from thirties_core.agent_demo import UNDO_COMMAND
            undo_alias = "/" + UNDO_COMMAND.lstrip("/").replace("-", "_")
            if cmd == "/brain":  # a turn of the conversation: stored by the turn itself
                self._reply(chat_id, self.conv_manager.send_user_message(text, via="telegram"))
                return
            if cmd in (UNDO_COMMAND, undo_alias):
                self._reply(chat_id, self.conv_manager.send_user_message(UNDO_COMMAND, via="telegram"))
                return
            if cmd in ("/new", "/clear"):  # kept at the end of the conversation it closes; the new one starts empty
                reply = "🆕 Started a new conversation. What's next?"
                sent = self.client.send_message(chat_id, reply, parse_mode="Markdown")
                self._record(text, reply, delivered=sent)
                self.conv_manager.new_conversation()
                return
            handlers = {"/start": self._cmd_help, "/help": self._cmd_help, "/now": self._cmd_now,
                        "/day": self._cmd_day, "/sync": self._cmd_sync, "/status": self._cmd_status}
            handler = handlers.get(cmd)
            if handler is None:
                reply, kept = f"Unknown command `{cmd}`. Send /help to view available commands.", None
            else:
                reply, kept = handler(chat_id)
            sent = self.client.send_message(chat_id, reply, parse_mode="Markdown")
            self._record(text, kept or reply, delivered=sent or kept is not None)  # a short form isn't what's queued
            return

        # Natural Conversation with Gemini
        self.client.send_chat_action(chat_id, "typing")
        try:
            manager = self.conv_manager
            for before in earlier:
                manager.enqueue(before.strip(), via="telegram")
            reply = manager.send_user_message(text, via="telegram")
            if not reply:
                return  # it went into a turn that was already answered (one reply to a burst)

            # Auto-push sync if plan changed
            if self.config.sync.enabled and self.config.sync.auto_push_on_change:
                try:
                    self.sync_engine.push()
                except Exception as e:
                    logger.debug("Post-message sync push failed: %s", e)

            self._reply(chat_id, reply)
        except Exception as e:
            logger.error("Error generating assistant reply: %s", e, exc_info=True)
            self.client.send_message(
                chat_id,
                f"⚠️ *Assistant Error*:\n`{e}`",
                parse_mode="Markdown",
            )

    def _reply(self, chat_id: int, reply: str) -> None:
        """A turn's reply, already in the conversation: if the phone didn't get it, the app shows a quiet mark."""
        if not self.client.send_message(chat_id, reply, parse_mode="Markdown"):
            try:
                if self.conv_manager.mark_delivery(reply, undelivered=True):
                    self._marked.add(plain_lists(reply))
            except Exception as e:
                logger.warning("Couldn't mark a reply as not delivered: %s", e)

    def _delivered_late(self, chat_id: Any, chunk: str) -> None:
        """Something queued got to the phone after all."""
        if self.service is not None and self.service.delivered_late(chunk):
            return
        found = next((k for k in self._marked if chunk in k), None)
        if found is not None:
            self._marked.discard(found)
            try:
                self.conv_manager.mark_delivery(chunk, undelivered=False)
            except Exception as e:
                logger.warning("Couldn't take the not-delivered mark off: %s", e)

    def _dropped(self, chat_id: Any, chunk: str) -> None:
        """A queued message was dropped (stale, or too old): a stored one keeps its mark; a notice is never stored."""
        if self.service is not None and self.service.dropped_stale(chunk):
            return
        found = next((k for k in self._marked if chunk in k), None)
        if found is not None:
            self._marked.discard(found)

    def _record(self, said: str, reply: str, delivered: bool = True) -> None:
        """What was typed on the phone and the answer, in the one conversation the app shows too."""
        try:
            self.conv_manager.record_exchange(said, plain_text(reply), via="telegram", undelivered=not delivered)
            if not delivered:
                self._marked.add(plain_lists(reply))
        except Exception as e:
            logger.warning("Couldn't keep a Telegram command in the conversation: %s", e)

    def _cmd_help(self, chat_id: int) -> tuple:
        """The commands in Telegram's menu, one plain line each; the same text goes to the phone and the chat."""
        from thirties_core import agent_demo
        msg = help_text(include_undo=agent_demo.for_manager(self.conv_manager))
        return msg, msg

    def _cmd_now(self, chat_id: int) -> tuple:
        """What's next (whats_next.py): what's on now, the rest of today, open stretches, what's on today's list
        with no time and what's not marked yet, the same as a reply or a notice shows. The "What's next"
        button sends this too."""
        from thirties_core import whats_next
        now = self._get_current_time()
        tools = self.conv_manager.tools
        plan = self.conv_manager.day_plan
        if not (plan.day_start <= now < plan.day_end):
            return f"It's {format_clock(now)}, and nothing is planned for now.", None
        mode = whats_next.asked_mode(self.config, getattr(self.scheduler, "state_db", None), plan.target_date)
        text = whats_next.summary(tools, now, mode)  # asked for: a mode given, so it's whole, whatever the settings
        whats_next.SentSummaries(getattr(self.scheduler, "state_db", None)).mark(plan, now, mode)
        return text or f"It's {format_clock(now)}, and nothing is planned for now.", None

    def _cmd_day(self, chat_id: int) -> tuple:
        """The whole day, laid out the same way as the assistant's schedule replies (messages.render_schedule):
        the phone and the app never show the day two different ways (10-24 12:03)."""
        from thirties_core.messages import missed_for, render_schedule
        plan = self.conv_manager.day_plan
        now = self._get_current_time()
        live = plan.day_start <= now < plan.day_end
        if live:
            from thirties_core.whats_next import SentSummaries
            SentSummaries(getattr(self.scheduler, "state_db", None)).mark(plan, now, whole_day=True)
        from thirties_core.item_path import labelled, labelled_plan, tasks_of  # a nested item with its parents
        tasks = tasks_of(self.conv_manager.tools)
        text = render_schedule(labelled_plan(plan, tasks), now if live else None, whole_day=True,
                               missed=labelled(missed_for(self.conv_manager.tools, now, muted_too=True)
                                               if live else [], tasks),
                               label="today")
        if live and getattr(self.conv_manager.tools, "assistant", None) is not None:
            from thirties_core.if_time import text_for
            text += text_for(self.conv_manager.tools.assistant)  # after the day's timed items
        title = f"📅 *Schedule for {plan.target_date.strftime('%A, %b %d')}*\n\n"
        return title + text, None

    def _cmd_sync(self, chat_id: int) -> tuple:
        self.client.send_chat_action(chat_id, "typing")
        try:
            pull_ok, pull_msg = self.sync_engine.pull()
            push_ok, push_msg = self.sync_engine.push()
            status = "✅ Sync Completed" if (pull_ok and push_ok) else "⚠️ Sync Partially Completed"
            return f"*{status}*\n\n📥 *Pull*: {pull_msg}\n📤 *Push*: {push_msg}", None
        except Exception as e:
            return f"❌ *Sync Error*: `{e}`", None

    def _cmd_status(self, chat_id: int) -> tuple:
        model_name = getattr(self.inference_engine, "model_name", "N/A")
        services = self.conv_manager.tools.services
        tasks_count = len(services.tasks) if services else 0
        notes_count = len(getattr(self, "active_notes", []) or [])
        sync_enabled = "Enabled" if self.config.sync.enabled else "Disabled"
        notify_enabled = getattr(self.config.assistant, "message_level", "medium").capitalize()

        msg = (
            "⚙️ *Thirties System Status*\n\n"
            f"🧠 *Assistant*: {BRAINS.get(self.conv_manager.brain_name, self.conv_manager.brain_name)}\n"
            f"🤖 *Model*: `{model_name}`\n"
            f"🔄 *Joplin Sync*: {sync_enabled}\n"
            f"🔔 *Block Buzzes*: {notify_enabled}\n"
            f"📋 *Backlog Tasks*: {tasks_count}\n"
            f"📒 *Active Notes*: {notes_count}\n"
            f"📱 *Connected Chats*: {len(self.active_chats)}"
        )
        assistant = BRAINS.get(self.conv_manager.brain_name, self.conv_manager.brain_name)
        return msg, f"Status: {assistant}, model {model_name}, sync {sync_enabled.lower()}, check-ins {notify_enabled}."

    def _asks_yes(self, chat_id, message_id) -> bool:
        db = getattr(self.scheduler, "state_db", None)
        if db is None or message_id is None:
            return False
        try:
            return [chat_id, message_id] in json.loads(db.get_sync_meta(YES_TARGETS_KEY) or "[]")
        except ValueError:
            return False

    def _keyboard_removed(self) -> Set[str]:
        db = self._db()
        try:
            return {str(c) for c in json.loads(db.get_sync_meta(f"{KEYBOARD_REMOVED_KEY}:{self._bot_id}") or "[]")} \
                if db is not None else set()
        except ValueError:
            return set()

    def _mark_keyboard_removed(self, chat_id: Any) -> None:
        db = self._db()
        if db is not None:
            done = sorted(self._keyboard_removed() | {str(chat_id)})
            db.set_sync_meta(f"{KEYBOARD_REMOVED_KEY}:{self._bot_id}", json.dumps(done))

    def remove_old_keyboard(self) -> None:
        """Once per chat, ever: an earlier version kept a "What's next" button under the chat, and Telegram keeps a
        keyboard until the bot sends a message that removes it. That message says where the day stands (what /now
        says) and nothing else, goes out the way every message does (so the app's chat has it once too), and is
        never repeated for a chat it reached. With no phone paired, nothing is sent and nothing is remembered."""
        pending = [c for c in self.allowed_chat_ids if str(c) not in self._keyboard_removed()]
        if not pending:
            return
        text, _ = self._cmd_now(pending[0])
        if self.service is not None:
            self.service.send(text, "notice", desktop=False, phone_chats=pending, reply_markup=REMOVE_KEYBOARD)
        else:
            sent = self.broadcast(text, chats=pending, reply_markup=REMOVE_KEYBOARD)
            try:
                self.conv_manager.add_assistant_message(plain_text(text), undelivered=not sent)
            except Exception as e:
                logger.warning("Couldn't keep a Telegram message in the conversation: %s", e)

    def broadcast(self, text: str, expires: Optional[datetime] = None, parse_mode: Optional[str] = "Markdown",
                  chats: Optional[Sequence[Any]] = None, reply_markup: Optional[Dict[str, Any]] = None) -> bool:
        """Send a message to the paired phone(s), or to the ``chats`` given. A notice that ``expires`` is dropped if
        it can't go before then. True when it reached a phone now. A message that removes the old keyboard
        (``reply_markup``) is remembered per chat once it got there."""
        sent = False
        for chat_id in list(self.allowed_chat_ids if chats is None else chats):
            extra = {"reply_markup": reply_markup} if reply_markup else {}
            ok = bool(self.client.send_message(chat_id, text, parse_mode=parse_mode, expires=expires, **extra))
            if ok and reply_markup == REMOVE_KEYBOARD:
                self._mark_keyboard_removed(chat_id)
            sent = ok or sent
        return sent

    # --- kept on this device across a restart: where reading stopped, and replies not yet delivered ---

    def _db(self):
        return getattr(self.scheduler, "state_db", None)

    def _saved_offset(self) -> Optional[int]:
        db = self._db()
        raw = db.get_setting(f"{OFFSET_KEY}:{self._bot_id}") if db is not None else None
        return int(raw) if raw and raw.lstrip("-").isdigit() else None

    def _save_offset(self, offset: Optional[int]) -> None:
        """Saved before the updates are answered: after a crash, a message is never acted on twice."""
        db = self._db()
        if db is not None and offset is not None:
            db.set_setting(f"{OFFSET_KEY}:{self._bot_id}", str(offset))

    def _save_unsent(self, items: List[tuple]) -> None:
        db = self._db()
        if db is not None:
            db.set_setting(UNSENT_KEY, json.dumps([list(i) for i in items]))

    def _restore_unsent(self) -> None:
        db = self._db()
        try:
            items = json.loads(db.get_setting(UNSENT_KEY) or "[]") if db is not None else []
            self.client.undelivered = [tuple(i) for i in items if isinstance(i, list) and len(i) >= 3]
        except Exception as e:
            logger.warning("Couldn't read the unsent Telegram messages: %s", e)

    def _edited(self, chat_id: int, message_id: Any, text: str) -> None:
        """An edit to a message already answered: never acted on again (that would repeat what it did). A small
        fix (a typo) passes quietly; any other change gets a note to send it as a new message."""
        if chat_id not in self.allowed_chat_ids:
            return
        before = self._answered.get((chat_id, message_id))
        if before is not None and _typo_fix(before, text):
            return
        logger.info("An edit to an answered message was not acted on")
        sent = self.client.send_message(chat_id, EDIT_NOTICE, parse_mode=None)
        self._record(f"(edited) {text}", EDIT_NOTICE, delivered=sent)

    def _remember(self, chat_id: int, message_id: Any, text: str) -> None:
        if message_id is None:
            return
        self._answered[(chat_id, message_id)] = text
        for key in list(self._answered)[:-50]:
            del self._answered[key]

    def _rest_of_burst(self, offset: Optional[int]) -> tuple:
        """After a message arrives, wait for a few seconds of quiet: quick messages sent one after another are
        one burst, answered once (A8, 10-26 10:17–10:18). Returns (more updates, the new offset)."""
        from thirties_core.turns import BURST_MAX_WAIT, BURST_QUIET
        more: List[Dict[str, Any]] = []
        deadline = time.monotonic() + BURST_MAX_WAIT
        while self.running and time.monotonic() < deadline:
            got = self.client.get_updates(offset=offset, timeout=int(BURST_QUIET))
            if not got:
                break
            for u in got:
                if u.get("update_id") is not None:
                    offset = u["update_id"] + 1
            more += got
        return more, offset

    def handle_updates(self, updates: List[Dict[str, Any]]) -> None:
        """Answer a batch of updates: commands one by one, and each chat's plain messages as one burst. An edit to a
        message in the same batch replaces it; an edit to one already answered is never acted on again."""
        bursts: Dict[int, List[str]] = {}
        waiting: Dict[Tuple[int, Any], int] = {}  # (chat, message id) -> its place in the chat's burst
        for u in updates:
            reaction = u.get("message_reaction")
            if reaction:  # a 👍 on a message that asks for a yes (the morning proposal) is that yes
                chat_id = (reaction.get("chat") or {}).get("id")
                emojis = {r.get("emoji") for r in reaction.get("new_reaction") or [] if r.get("type") == "emoji"}
                if chat_id is not None and emojis & THUMBS_UP and self._asks_yes(chat_id, reaction.get("message_id")):
                    bursts.setdefault(chat_id, []).append("👍")
                continue
            edited = u.get("edited_message")
            msg = u.get("message") or edited
            if not msg:
                continue
            chat_id = msg.get("chat", {}).get("id")
            text = msg.get("text", "")
            message_id = msg.get("message_id")
            if chat_id is None or not text:
                continue
            if edited is not None and not u.get("message"):
                if message_id is not None and (chat_id, message_id) in waiting:  # not answered yet: the edit is it
                    bursts[chat_id][waiting[(chat_id, message_id)]] = text
                else:
                    self._edited(chat_id, message_id, text)
                continue
            if _answered_at_once(text):
                self._remember(chat_id, message_id, text)
                self.handle_message(chat_id, text)
            else:
                bursts.setdefault(chat_id, []).append(text)
                if message_id is not None:
                    waiting[(chat_id, message_id)] = len(bursts[chat_id]) - 1
        for (chat_id, message_id), at in waiting.items():
            self._remember(chat_id, message_id, bursts[chat_id][at])
        for chat_id, texts in bursts.items():
            self.handle_message(chat_id, texts[-1], earlier=texts[:-1])

    def poll_forever(self) -> None:
        """Answer messages until stopped. Another computer polling the same bot makes Telegram refuse
        one of the two (HTTP 409); then this one backs off, since only one computer should run the bridge."""
        self.running = True
        self.register_commands()
        try:
            self.remove_old_keyboard()
        except Exception as e:
            logger.warning("Couldn't take the old keyboard away: %s", e)
        offset: Optional[int] = self._saved_offset()
        while self.running:
            try:
                self.register_commands()
                updates = self.client.get_updates(offset=offset, timeout=25)
                if self.client.undelivered:
                    self.client.flush_undelivered()  # Telegram is answering again
                for u in updates:
                    update_id = u.get("update_id")
                    if update_id is not None:
                        offset = update_id + 1
                if any(not _answered_at_once(str(((u.get("message") or {}).get("text") or "/"))) for u in updates):
                    more, offset = self._rest_of_burst(offset)
                    updates += more
                if updates:
                    self._save_offset(offset)
                self.handle_updates(updates)
            except urllib.error.HTTPError as e:
                if e.code == 409:
                    logger.warning("Another computer is running the Telegram bridge for this bot; backing off.")
                    time.sleep(60)
                else:
                    logger.error("Telegram polling error: %s", e)
                    time.sleep(5)
            except Exception as e:
                if self.running:
                    logger.error("Polling error: %s (sleeping 5s)", e)
                    time.sleep(5.0)

    def _menu_commands(self) -> List[Dict[str, str]]:
        from thirties_core import agent_demo
        if agent_demo.for_manager(self.conv_manager):
            return list(MENU_COMMANDS) + [AGENT_UNDO_MENU]
        return list(MENU_COMMANDS)

    def register_commands(self) -> None:
        """Once per run (or when undo availability changes): the commands in Telegram's menu."""
        commands = self._menu_commands()
        has_undo = any(c["command"] == AGENT_UNDO_MENU["command"] for c in commands)
        if self._menu_set and self._menu_has_undo == has_undo:
            return
        if self.client.set_my_commands(commands):
            self._menu_set = True
            self._menu_has_undo = has_undo

    def start(self) -> None:
        """Run standalone (a developer tool; the app runs the bridge inside its background service)."""
        bot_user = self.client.get_me().get("username", "")
        logger.info("Thirties Telegram bridge running as @%s.", bot_user)
        self.conv_manager.warm_in_background()
        self.poll_forever()

    def stop(self) -> None:
        """Stop the bridge gracefully."""
        self.running = False
        logger.info("Thirties Telegram Bridge stopped.")


def check_setup(cfg: ThirtiesConfig) -> bool:
    """Print a checklist of everything the bridge needs. Returns True if it can run."""
    from thirties_core.config import get_default_config_path
    from thirties_core.inference import AntigravityInferenceEngine, GeminiInferenceEngine

    ok = True

    def line(passed: Optional[bool], label: str, detail: str = "") -> None:
        mark = {True: "✅", False: "❌", None: "⚠️ "}[passed]
        print(f"{mark} {label}{': ' + detail if detail else ''}")

    path = get_default_config_path()
    line(path.is_file() or None, "Config file", str(path) if path.is_file() else f"{path} not found (using defaults)")

    token = cfg.telegram.bot_token.strip()
    if not token:
        ok = False
        line(False, "Bot token", "set [telegram] bot_token (get one from @BotFather)")
    else:
        try:
            me = TelegramClient(token).get_me()
            line(True, "Bot token", f"connected as @{me.get('username', '?')}")
        except Exception as e:
            ok = False
            line(False, "Bot token", f"Telegram rejected it: {e}")

    if cfg.telegram.allowed_chat_ids:
        line(True, "Allowed chats", ", ".join(str(c) for c in cfg.telegram.allowed_chat_ids))
    else:
        line(False, "Paired phone", "none yet: pair it in the app (Preferences → Phone)")
        ok = False

    engine = get_inference_engine(cfg)
    name = type(engine).__name__
    if isinstance(engine, (GeminiInferenceEngine, AntigravityInferenceEngine)):
        try:
            reply = engine.chat([{"role": "user", "content": "Reply with the single word: ready"}])
            passed = "ready" in reply.get("content", "").lower()
            ok = ok and passed
            line(passed, "Model", f"{name} ({engine.model}) replied: {reply.get('content', '')[:80]!r}")
        except Exception as e:
            ok = False
            line(False, "Model", f"{name}: {e}")
    else:
        ok = False
        line(False, "Model", f"{name}: no working model backend. Install and sign in to agy, or set "
             "[inference] backend = \"gemini_api\" and gemini_api_key")

    joplin_db = cfg.resolve_joplin_db_path()
    line(bool(joplin_db) or None, "Joplin backlog", str(joplin_db) if joplin_db else "database not found; the assistant will have no backlog")
    if cfg.sync.enabled:
        has_token = bool(cfg.joplin.api_token)
        line(has_token or None, "Joplin sync", "enabled" if has_token else
             "enabled but [joplin] api_token is empty; set it, or set [sync] enabled = false")

    gen = cfg.general
    line(None, "Location", f"lat {gen.latitude}, lon {gen.longitude}, {gen.timezone} (sunrise/sunset come from this)")
    print("\nReady to run." if ok else "\nFix the ❌ items above, then run --check again.")
    return ok


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(description="Thirties Headless Telegram Bridge")
    parser.add_argument("--token", type=str, default="", help="Telegram Bot Token")
    parser.add_argument("--config", type=str, default="", help="Path to config.toml")
    parser.add_argument("--no-notify", action="store_true", help="Disable proactive block buzzes")
    parser.add_argument("--check", action="store_true", help="Check the setup (token, model, Joplin, location) and exit")
    args = parser.parse_args()

    cfg = load_config(args.config if args.config else None)
    if cfg.load_error:
        logger.error("Not starting: the config file couldn't be read: %s", cfg.load_error)
        sys.exit(1)
    if args.token:
        cfg.telegram.bot_token = args.token
    if args.no_notify:
        cfg.assistant.message_level = "off"
    if args.check:
        sys.exit(0 if check_setup(cfg) else 1)

    from thirties_core.background import BackgroundService
    service = BackgroundService(cfg)

    def sig_handler(sig, frame):
        print("\nShutting down...")
        service.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)
    service.start()
    while service.running:
        time.sleep(1)


if __name__ == "__main__":
    main()
