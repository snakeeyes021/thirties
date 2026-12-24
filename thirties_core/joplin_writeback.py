"""Writing back to Joplin: checking tasks off, adding tasks, breaking a task into subtasks.

Every change goes through Joplin's local Data API (the Web Clipper service),
never into its files. Joplin only answers while it's running, so changes go
through an outbox: delivered at once when Joplin is up, otherwise kept and
retried (and, if the user allows it, Joplin is started to receive them).

The note-body edits are pure functions over Markdown checklists, so they keep
the user's indentation and touch only the lines they mean to.
"""

from __future__ import annotations

import contextvars
import difflib
import hashlib
import json
import logging
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.astronomy import get_current_time
from thirties_core.joplin_engine import CHECKBOX_REGEX, DONE_CHECKBOX_REGEX, HEADING_REGEX, JoplinAPIClient

logger = logging.getLogger(__name__)

# --- writes in flight, by note id: a sync reading a note mid-write never takes it as the user's edit (full_day.py) ---
import threading  # noqa: E402

_IN_FLIGHT: Dict[str, int] = {}
_IN_FLIGHT_LOCK = threading.Lock()


def writing_to(note_id: str) -> bool:
    """A write of Thirties' own to this note is being applied right now."""
    with _IN_FLIGHT_LOCK:
        return _IN_FLIGHT.get(str(note_id or ""), 0) > 0
# --- end writes in flight ---


# --- note body edits (pure) ---

def _open_item(line: str, title: str, ticked_too: bool = False) -> Optional[re.Match]:
    m = CHECKBOX_REGEX.match(line) or (DONE_CHECKBOX_REGEX.match(line) if ticked_too else None)
    return m if m and m.group(2).strip() == title.strip() else None


def check_off(body: str, title: str, occurrence: int = 0) -> Optional[str]:
    """Tick the open checklist item with this text (the n-th one if repeated); None if it's gone."""
    lines = body.splitlines(keepends=True)
    seen = 0
    for i, line in enumerate(lines):
        m = _open_item(line.rstrip("\r\n"), title)
        if m:
            if seen == occurrence:
                ending = line[len(line.rstrip("\r\n")):]
                lines[i] = f"{m.group(1)}- [x] {m.group(2).strip()}{ending}"
                return "".join(lines)
            seen += 1
    return None


def _indent_unit(lines: List[str]) -> str:
    """The note's own nesting step (tab, 2 or 4 spaces), from its existing nested items."""
    widths = []
    for line in lines:
        m = CHECKBOX_REGEX.match(line) or DONE_CHECKBOX_REGEX.match(line)
        if m and m.group(1):
            if "\t" in m.group(1):
                return "\t"
            widths.append(len(m.group(1)))
    return " " * min(widths) if widths else "    "


def insert_subtasks(body: str, parent_title: Optional[str], steps: List[str], occurrence: int = 0,
                    ticked_too: bool = False) -> Optional[str]:
    """Add steps as open items nested under a checklist item, after any children it already has.

    With ``parent_title`` None (a to-do note broken down), the steps go at the end of the note.
    ``ticked_too`` lets the parent be a ticked item (a routine note's items stay ticked between days).
    Returns None if the parent item is gone.
    """
    steps = [s.strip() for s in steps if s.strip()]
    lines = body.splitlines()
    if parent_title is None:
        return append_task(body, steps[0], None, more=steps[1:])
    unit = _indent_unit(lines)
    seen = 0
    for i, line in enumerate(lines):
        m = _open_item(line, parent_title, ticked_too)
        if not m:
            continue
        if seen < occurrence:
            seen += 1
            continue
        indent = m.group(1)
        width = len(indent.replace("\t", "    "))
        end = i + 1
        while end < len(lines):
            child = CHECKBOX_REGEX.match(lines[end]) or DONE_CHECKBOX_REGEX.match(lines[end])
            if child and len(child.group(1).replace("\t", "    ")) > width:
                end += 1
            elif not lines[end].strip() and end + 1 < len(lines) and lines[end + 1].startswith(indent + unit):
                end += 1
            else:
                break
        new = [f"{indent}{unit}- [ ] {s}" for s in steps]
        out = lines[:end] + new + lines[end:]
        return "\n".join(out) + ("\n" if body.endswith("\n") else "")
    return None


DONE_HEADING_RE = re.compile(r"(done|completed?|finished|archived?)\b", re.IGNORECASE)
IF_TIME_HEADING_RE = re.compile(r"^if there'?s time\s*:?$", re.IGNORECASE)  # if_time.py: new lines go above it


def append_task(body: str, title: str, section: Optional[str] = None, more: Optional[List[str]] = None) -> str:
    """Add open items at the end of a section's list (by heading text) or of the note."""
    items = [f"- [ ] {t.strip()}" for t in [title] + list(more or []) if t.strip()]
    lines = body.splitlines()
    start, stop = 0, len(lines)
    done_head = next((i for i, l in enumerate(lines)
                      if HEADING_REGEX.match(l) and (DONE_HEADING_RE.match(HEADING_REGEX.match(l).group(1).strip())
                                                     or IF_TIME_HEADING_RE.match(HEADING_REGEX.match(l).group(1).strip()))),
                     None)
    if done_head is not None and not section:  # a Done section is for finished things: add above it
        stop = done_head
    if section:
        heads = [(i, HEADING_REGEX.match(l).group(1).strip()) for i, l in enumerate(lines) if HEADING_REGEX.match(l)]
        here = next((n for n, (_, text) in enumerate(heads) if text.lower() == section.strip().lower()), None)
        if here is None:
            lines += ([""] if lines and lines[-1].strip() else []) + [f"## {section.strip()}"]
            start = stop = len(lines)
        else:
            start = heads[here][0] + 1
            stop = heads[here + 1][0] if here + 1 < len(heads) else len(lines)
    last = max((i for i in range(start, stop)
                if CHECKBOX_REGEX.match(lines[i]) or DONE_CHECKBOX_REGEX.match(lines[i])), default=None)
    at = last + 1 if last is not None else stop
    if last is None:
        while at > start and not lines[at - 1].strip():
            at -= 1
    out = lines[:at] + items + lines[at:]
    return "\n".join(out) + "\n"


def _item_end(lines: List[str], i: int) -> int:
    """The line after item ``i`` and the items nested under it."""
    m = CHECKBOX_REGEX.match(lines[i]) or DONE_CHECKBOX_REGEX.match(lines[i])
    width = len(m.group(1).replace("\t", "    "))
    end = i + 1
    while end < len(lines):
        child = CHECKBOX_REGEX.match(lines[end]) or DONE_CHECKBOX_REGEX.match(lines[end])
        if not (child and len(child.group(1).replace("\t", "    ")) > width):
            break
        end += 1
    return end


def remove_item(body: str, title: str, occurrence: int = 0, state: str = "any", top: bool = False,
                section: str = "", outside: str = "") -> Optional[str]:
    """Take an item and anything nested under it off the list; None if it's gone. ``state`` says which copies
    count ("open", "ticked" or "any"), and ``occurrence`` which of those (a queued removal of an open line must
    never take a copy that was ticked meanwhile). ``top``: never a line nested in a group; ``section``: only the
    lines under that heading, and ``outside``: never those."""
    lines = body.splitlines()
    seen, heading = 0, ""
    for i, line in enumerate(lines):
        h = HEADING_REGEX.match(line)
        if h:
            heading = h.group(1).strip().rstrip(":").lower()
        if (top and line[:1] in (" ", "\t")) or (section and heading != section.lower()) \
                or (outside and heading == outside.lower()):
            continue
        if state == "open":
            m = CHECKBOX_REGEX.match(line)
        elif state == "ticked":
            m = DONE_CHECKBOX_REGEX.match(line)
        else:
            m = CHECKBOX_REGEX.match(line) or DONE_CHECKBOX_REGEX.match(line)
        if not (m and m.group(2).strip() == title.strip()):
            continue
        if seen < occurrence:
            seen += 1
            continue
        out = lines[:i] + lines[_item_end(lines, i):]
        return "\n".join(out) + ("\n" if body.endswith("\n") and out else "")
    return None


def open_copies(body: str, title: str) -> int:
    return sum(1 for line in body.splitlines() if _open_item(line, title))


def today_reset(body: str, removes: List[Dict[str, Any]], clear_only: List[str]) -> str:
    """The morning's whole change to Today, worked out on one fresh copy and written once (version-checked): each
    line to take off (one already gone is skipped), then the ticked lines that are safe to clear."""
    for r in removes:
        new = remove_item(body, r["title"], int(r.get("occurrence") or 0), r.get("state") or "any",
                          bool(r.get("top")), r.get("section") or "", r.get("outside") or "")
        if new is not None:
            body = new
    return clear_ticked(body, clear_only)


def untick_all(body: str) -> str:
    """Every item open again (a routine note, each morning)."""
    return "".join(re.sub(r"^([ \t]*)-\s*\[[xX]\]", r"\1- [ ]", line) for line in body.splitlines(keepends=True))


def clear_ticked(body: str, only: Optional[List[str]] = None) -> str:
    """Drop ticked items and what's nested under them (the day's list, once the day is over). With ``only``, just
    the ticked items worded so: a ticked line nobody has filed yet stays."""
    keep_out = {t.strip() for t in only} if only is not None else None
    lines = body.splitlines()
    out, i = [], 0
    while i < len(lines):
        m = DONE_CHECKBOX_REGEX.match(lines[i])
        if m and (keep_out is None or m.group(2).strip() in keep_out):
            i = _item_end(lines, i)
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out) + ("\n" if body.endswith("\n") and out else "")


# --- launching Joplin ---

def _in_flatpak() -> bool:
    return Path("/.flatpak-info").exists() or bool(os.environ.get("FLATPAK_ID"))


def _host(cmd: List[str]) -> List[str]:
    return ["flatpak-spawn", "--host"] + cmd if _in_flatpak() else cmd


def joplin_launch_command() -> Optional[List[str]]:
    """How to start the user's Joplin desktop app, wherever it's installed; None if it isn't."""
    try:
        if subprocess.run(_host(["flatpak", "info", "net.cozic.joplin_desktop"]), capture_output=True,
                          timeout=5).returncode == 0:
            return _host(["flatpak", "run", "net.cozic.joplin_desktop"])
    except (OSError, subprocess.SubprocessError):
        pass
    for name in ("joplin-desktop", "joplin"):
        try:
            found = subprocess.run(_host(["sh", "-c", f"command -v {name}"]), capture_output=True, text=True, timeout=5)
            if found.returncode == 0 and found.stdout.strip():
                return _host([found.stdout.strip()])
        except (OSError, subprocess.SubprocessError):
            pass
    apps = Path.home() / "Applications"
    for image in sorted(apps.glob("Joplin*.AppImage")) if apps.is_dir() else []:
        return _host([str(image)])
    return None


def tray_available() -> bool:
    """Whether the desktop shows tray icons (GNOME needs the AppIndicator extension), so Joplin can
    start minimized to the tray instead of opening a window."""
    try:
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        reply = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
                              GLib.Variant("(s)", ("org.kde.StatusNotifierWatcher",)), None,
                              Gio.DBusCallFlags.NONE, 2000, None)
        return bool(reply.unpack()[0])
    except Exception:
        return False


def launch_joplin() -> bool:
    cmd = joplin_launch_command()
    if not cmd:
        return False
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except OSError as e:
        logger.warning("Could not start Joplin: %s", e)
        return False


# --- connecting (the access request Joplin shows as a Grant dialog) ---

def request_access(host: str = "127.0.0.1", port: int = 41184) -> str:
    """Ask Joplin for API access; it shows the user a dialog. Returns the request's auth token."""
    req = urllib.request.Request(f"http://{host}:{port}/auth", data=b"", method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())["auth_token"]


def check_access(auth_token: str, host: str = "127.0.0.1", port: int = 41184) -> Tuple[str, Optional[str]]:
    """("waiting" | "accepted" | "rejected", the API token once accepted)."""
    url = f"http://{host}:{port}/auth/check?" + urllib.parse.urlencode({"auth_token": auth_token})
    with urllib.request.urlopen(url, timeout=5) as resp:
        data = json.loads(resp.read())
    return data.get("status", "waiting"), data.get("token")


def clipper_running(host: str = "127.0.0.1", port: int = 41184) -> bool:
    return JoplinAPIClient(host, port, "").ping()


# --- delivering changes ---

# The turn a write came from (a user's message), set by the conversation for the length of a turn; a queued write
# carries it into the outbox, so the log says why even when Joplin was closed at the time.
current_turn: contextvars.ContextVar[str] = contextvars.ContextVar("current_turn", default="")

_WRITES_SCHEMA = """
CREATE TABLE IF NOT EXISTS joplin_writes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    op TEXT NOT NULL,
    note_id TEXT NOT NULL DEFAULT '',
    note_title TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    removed TEXT NOT NULL DEFAULT '[]',
    added TEXT NOT NULL DEFAULT '[]',
    turn TEXT NOT NULL DEFAULT ''
);
"""


class WriteLog:
    """Every write Thirties makes to Joplin, as it lands: the operation, the lines it took out and put in, and the
    message that caused it (heavy principle 2: every write is recorded and scored)."""

    def __init__(self, db) -> None:
        self.db = db
        with db._get_connection() as conn:
            conn.executescript(_WRITES_SCHEMA)

    def record(self, op: Dict[str, Any], note_title: str, ok: bool, message: str = "", before: str = "",
               after: str = "", note_id: Optional[str] = None) -> None:
        old, new = before.splitlines(), after.splitlines()
        removed, added = [], []
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes():
            if tag in ("replace", "delete"):
                removed += old[i1:i2]
            if tag in ("replace", "insert"):
                added += new[j1:j2]
        clean = {k: v for k, v in op.items() if not k.startswith("_") or k == "_id"}
        with self.db._get_connection() as conn:
            conn.execute("INSERT INTO joplin_writes (at, op, note_id, note_title, ok, message, removed, added, turn) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (datetime.now(timezone.utc).isoformat(), json.dumps(clean),
                          str(op.get("note_id", "") if note_id is None else note_id),
                          note_title, int(ok), message, json.dumps(removed), json.dumps(added),
                          str(op.get("_turn") or "")))

    def since(self, at_iso: str = "") -> List[Dict[str, Any]]:
        with self.db._get_connection() as conn:
            rows = conn.execute("SELECT * FROM joplin_writes WHERE at >= ? ORDER BY id", (at_iso,)).fetchall()
        out = []
        for r in rows:
            d = dict(r) if hasattr(r, "keys") else dict(zip(("id", "at", "op", "note_id", "note_title", "ok", "message",
                                                               "removed", "added", "turn"), r))
            d["op"], d["removed"], d["added"] = json.loads(d["op"]), json.loads(d["removed"]), json.loads(d["added"])
            out.append(d)
        return out


# Operations that change a note's structure or move items between notes, applied by thirties_core/note_ops.py.
STRUCTURE_OPS = {"rename", "split", "move", "untick", "file_done", "unfile_done", "worked_on", "move_many",
                 "file_dropped", "unfile_dropped", "create_list"}


# Changes whose title only finds an item already in a note (its new wording, if any, is in another field): a
# placeholder there can't reach the list, so it's never a reason to refuse the change
LOOKUP_ONLY_OPS = ("complete", "untick", "remove", "move", "move_many", "rename", "split", "break_down")


class JoplinWriter:
    """Delivers write-back operations now if Joplin is up, else queues them in the outbox."""

    MAX_ATTEMPTS = 5  # with Joplin up; a change it refuses that often is parked (one was retried 1,557 times)
    MAX_TRIES = 50    # any change, however it fails (Joplin away included): set aside after this many tries
    MAX_HELD = timedelta(days=3)  # a change waiting on the other copy of Joplin this long is set aside
    VERSION_TRIES = 3  # a note that keeps changing under a write: start again from a fresh read this many times
    # A day's housekeeping is meant for that day only (an end-of-day clear queued while Joplin was closed ran
    # the next morning on the new day's ticks). Callers that know the day's end pass valid_until themselves.
    DAY_BOUND = {"untick_all": timedelta(hours=12), "clear_ticked": timedelta(hours=12),
                 "today_reset": timedelta(hours=12)}

    def __init__(self, config, state_db, api: Optional[JoplinAPIClient] = None) -> None:
        self.cfg = config.joplin
        self.db = state_db
        self.api = api or JoplinAPIClient(self.cfg.api_host, self.cfg.api_port, self.cfg.api_token)
        self._launched_at = 0.0

    @property
    def allowed(self) -> bool:
        # The desktop app's token, or the sync peer (joplin_peer.py), which has its own and needs no desktop app.
        return bool(self.cfg.write_back and (self.cfg.api_token or self.cfg.peer_enabled))

    def _held(self, op: Dict[str, Any]) -> bool:
        """A note of this change was last changed through the other copy of Joplin (the desktop app or the sync
        peer), which hasn't caught up yet: it waits in the outbox rather than make Joplin keep two versions."""
        holds = getattr(self.api, "holds", None)
        if holds is None:
            return False
        try:
            return holds([n for n in (op.get("note_id"), op.get("to_note_id")) if n]) is True
        except Exception as e:
            logger.warning("Couldn't check the Joplin write fence: %s", e)
            return False

    @classmethod
    def stamp(cls, op: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
        """The change with its stable id and, for a day's housekeeping, the end of its validity."""
        now = now or get_current_time(timezone.utc)
        out = dict(op)
        out.setdefault("_id", uuid.uuid4().hex[:12])
        if not out.get("valid_until") and out.get("op") in cls.DAY_BOUND:
            out["valid_until"] = (now + cls.DAY_BOUND[out["op"]]).isoformat()
        return out

    @staticmethod
    def expired(op: Dict[str, Any], now: Optional[datetime] = None) -> bool:
        until = op.get("valid_until")
        if not until:
            return False
        try:
            end = datetime.fromisoformat(str(until))
        except ValueError:
            return False
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        return (now or get_current_time(timezone.utc)) > end

    def submit(self, op: Dict[str, Any]) -> Tuple[str, str]:
        """("done" | "queued" | "failed" | "not_allowed", message). Never blocks long. After "done",
        ``last_edits`` holds what landed: [(note_id, title, before, after)]."""
        from thirties_core.verbs.scope import active_staging_writer, is_submitting_verb_joplin
        verb_submit = is_submitting_verb_joplin()
        staging = active_staging_writer()
        if staging is not None and not verb_submit:
            state, msg = staging.submit(op)
            self.last_edits = list(staging.last_edits)
            return state, msg
        self.last_edits: List[Tuple[Optional[str], str, str, str]] = []
        op = self.stamp(op)
        refused = self._refuse_id_text(op)
        if refused:
            return "failed", refused
        if not self.allowed:
            return "not_allowed", "Thirties isn't allowed to change Joplin (Preferences → Tasks)."
        if any(str(op.get(k) or "").startswith("media:") for k in ("note_id", "to_note_id")):
            # a watchlist item isn't in Joplin: it's done in Thirties' own record, never queued (one such write was
            # retried for two weeks)
            return "failed", "not a Joplin item: it's recorded in Thirties."
        if current_turn.get():  # written because of a model's turn: no placeholder may reach the user's lists
            from thirties_core.privacy import leftover_placeholder
            lookup = ("title", "parent_title") if op.get("op") in LOOKUP_ONLY_OPS else ()  # what it finds, not writes
            found = leftover_placeholder({k: v for k, v in op.items() if not k.startswith("_")
                                          and not k.endswith("id") and k not in ("key", "month", "day") + lookup})
            if found:
                return "failed", (f"not written: the text still holds a hidden detail ({found}) where the real "
                                  "wording goes; ask the user how it should read.")
        # --- the user's words have to say it: dropped for good, or done (write_guard.py) ---
        if current_turn.get() and not verb_submit:
            from thirties_core.write_guard import refused as unsaid
            why = unsaid(op, current_turn.get(), self.db)
            if why:
                logger.info("Refused a Joplin change the user's words don't ask for: %s", op.get("op"))
                try:
                    WriteLog(self.db).record(op, str(op.get("title") or ""), False, why, "", "")
                except Exception as e:  # the log must never stop the refusal
                    logger.warning("Couldn't log the refused change: %s", e)
                return "failed", why
        # --- end the user's words ---
        if current_turn.get() and "_turn" not in op:
            op = {**op, "_turn": current_turn.get()[:500]}
        if self.api.ping() and not self._held(op):
            ok, msg = self._apply(op)
            self.last_edits = list(getattr(self, "_edits", []) or [])
            if ok or msg.startswith("gone:"):
                return ("done", msg) if ok else ("failed", msg[5:])
        self.db.outbox_add(json.dumps(op), datetime.now(timezone.utc).isoformat())
        if self.cfg.peer_enabled:
            return "queued", "Joplin isn't reachable right now; the change goes through as soon as it is."
        return "queued", "Joplin isn't running; it'll be updated as soon as Joplin is open."

    def _refuse_id_text(self, op: Dict[str, Any]) -> str:
        """A change that would write an item id (or another id-like token) into a note as if it were words:
        refused and logged, never written (list_reading.refused_text). "" when the change is fine."""
        from thirties_core.list_reading import refused_text
        bad = refused_text(op)
        if bad is None:
            return ""
        why = "not written: that text is an id, not the item's words; name the item by its words instead."
        logger.warning("Refused a Joplin change that would write an id as text: %s", op.get("op"))
        try:
            WriteLog(self.db).record(op, str(op.get("title") or ""), False, why, "", "")
        except Exception as e:  # the log must never stop the refusal
            logger.warning("Couldn't log the refused change: %s", e)
        return why

    def flush(self, launch: bool = True, wait_seconds: float = 45.0) -> int:
        """Deliver queued operations; returns how many were delivered. Call from a background thread."""
        pending = self.db.outbox_pending()
        if not pending or not self.allowed:
            return 0
        if not self.api.ping():
            if self.cfg.peer_enabled:  # the sync peer brings itself up (joplin_peer.py): no need to open the app
                return 0
            if not (launch and self.cfg.launch_when_needed) or time.time() - self._launched_at < 600:
                return 0
            if not launch_joplin():
                return 0
            self._launched_at = time.time()
            deadline = time.time() + wait_seconds
            while time.time() < deadline and not self.api.ping():
                time.sleep(2)
            if not self.api.ping():
                return 0
        delivered = 0
        now = datetime.now(timezone.utc)
        for row in pending:
            op = json.loads(row["op"])
            if self.expired(op):  # meant for a day that's over: never applied late
                self._set_aside(row, op, "expired: it was meant for a day that's over")
                continue
            if row.get("attempts", 0) >= self.MAX_TRIES:  # tried too often, however it failed: set aside, once
                self._set_aside(row, op, f"set aside after {row.get('attempts', 0)} tries")
                continue
            if self._held(op):
                try:
                    waited = now - datetime.fromisoformat(row.get("created_at") or "")
                except ValueError:
                    waited = timedelta(0)
                if waited > self.MAX_HELD:  # the other copy never caught up: don't hold the queue forever
                    self._set_aside(row, op, "set aside: the other copy of Joplin never caught up")
                    continue
                break  # the other copy of Joplin hasn't synced this note yet: wait, keeping the order
            try:
                ok, msg = self._apply(op)
            except Exception as e:  # one broken change never stops the rest of the outbox (it's retried, then parked)
                logger.warning("A Joplin change failed: %s", e)
                ok, msg = False, f"Couldn't apply the change: {e}"
            if ok:
                self.db.outbox_done(row["id"])
                delivered += 1
            elif msg.startswith("gone:"):
                self.db.outbox_fail(row["id"], msg[5:])
            elif not self.api.ping():
                self.db.outbox_attempt(row["id"], msg, json.dumps(op))  # with what was sent, if anything
                break  # Joplin went away; keep the order
            elif row.get("attempts", 0) + 1 >= self.MAX_ATTEMPTS:  # Joplin is up and keeps refusing this one:
                self.db.outbox_fail(row["id"], msg)               # park it, so it can't hold up the rest
            else:
                self.db.outbox_attempt(row["id"], msg, json.dumps(op))
        return delivered

    def _set_aside(self, row: Dict[str, Any], op: Dict[str, Any], why: str) -> None:
        """A change that can't go through is parked (state 'failed'), never retried, and logged once."""
        self.db.outbox_fail(row["id"], why)
        logger.warning("A Joplin change was set aside (%s): %s %r", why, op.get("op"), str(op.get("title") or "")[:80])

    # --- the operations ---

    # Every note write is checked against the note's version just before it's made, and read back after,
    # and recognised if it already landed:
    # - read the note, work out the change, then re-read its version: if it changed meanwhile (an edit typed in the
    #   open note, or synced from a phone), start again from the fresh copy rather than write over it;
    # - after writing, a failed or lost reply is settled by reading the note back: it landed, it didn't, or Joplin
    #   is gone and nobody knows;
    # - in that last case the change remembers what it sent (op["_sent"], a digest per note), so a retry that finds
    #   the note exactly as sent knows it's done, and never applies it twice.

    def _read(self, note_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
        note = self.api.get_note(note_id, fields="id,title,body,updated_time")
        if not note or "body" not in note:
            if self.api.ping():  # Joplin is up, so the note is what's missing
                return None, "gone: the note isn't in Joplin any more."
            return None, "Couldn't read the note from Joplin."
        return note, ""

    def _unchanged(self, note: Dict[str, Any]) -> Optional[bool]:
        """Whether the note is still as it was read (None: Joplin can't be asked)."""
        fresh = self.api.get_note(note["id"], fields="id,body,updated_time")
        if not fresh or "body" not in fresh:
            return None
        return fresh["body"] == note["body"] and fresh.get("updated_time") == note.get("updated_time")

    def _put(self, note_id: str, before: str, new: str) -> str:
        """Write a note's body: "landed", "refused" (Joplin kept the old body), "changed" (someone else changed it,
        and this write didn't land) or "unknown" (Joplin went away before it could be read back)."""
        ok = self.api.update_note(note_id, {"body": new})
        if ok:
            return "landed"
        back = self.api.get_note(note_id, fields="id,body,updated_time")  # the reply may have been lost
        if not back or "body" not in back:
            return "unknown"
        if back["body"] == new:
            return "landed"
        return "refused" if back["body"] == before else "changed"

    def _sent(self) -> Dict[str, str]:
        return self._op.setdefault("_sent", {}) if self._op is not None else {}

    def _landed_before(self, note: Dict[str, Any]) -> bool:
        """This change was sent to this note before, Joplin went away before confirming, and the note is exactly as
        it was sent: it landed."""
        sent = (self._op or {}).get("_sent") or {}
        return sent.get(note["id"]) == _digest(note["body"])

    def _edit_body(self, note_id: str, edit) -> Tuple[bool, str]:
        for _ in range(self.VERSION_TRIES):
            note, why = self._read(note_id)
            if note is None:
                return False, why
            if self._landed_before(note):
                return True, "already in Joplin"
            new = edit(note["body"])
            if new is None:
                return False, "gone: the item isn't in the note any more (it was changed in Joplin)."
            if new == note["body"]:
                return True, ""  # already as it should be: nothing to write
            still = self._unchanged(note)
            if still is None:
                return False, "Couldn't read the note from Joplin."
            if not still:
                continue  # changed while this change was worked out: start again from the fresh copy
            result = self._put(note_id, note["body"], new)
            if result == "landed":
                self._edits.append((note_id, note.get("title", ""), note["body"], new))
                return True, ""
            if result == "unknown":
                self._sent()[note_id] = _digest(new)
                return False, "Couldn't confirm the change with Joplin."
            if result == "refused":
                return False, "Joplin didn't accept the change."
        return False, "The note kept changing while Thirties wrote to it; it'll try again."

    def _edit_bodies(self, edits: List[Tuple[str, Any]]) -> Tuple[bool, str]:
        """Several note edits as one change (an item moved from one note to another): every edit is worked out
        before anything is written, so an item that's gone changes nothing. They're computed in order and written
        in reverse, the receiving note first, so a failure halfway leaves a copy, never a loss."""
        for _ in range(self.VERSION_TRIES):
            notes: Dict[str, Dict[str, Any]] = {}
            for note_id, _ in edits:
                if note_id not in notes:
                    note, why = self._read(note_id)
                    if note is None:
                        return False, why
                    notes[note_id] = note
            bodies = {nid: n["body"] for nid, n in notes.items()}
            # sent before Joplin went away, and exactly as sent: those notes are done, and their edits aren't worked
            # out again (the item they move is already gone from where it was)
            landed = {nid for nid, n in notes.items() if self._landed_before(n)}
            # written in reverse, so the first edit's note is written after the others: when it landed, so had
            # they (even one edited since), so the whole change is done and nothing is worked out again
            if landed == set(notes) or (landed and edits[0][0] in landed):
                return True, "already in Joplin"
            for note_id, edit in edits:
                if note_id in landed:
                    continue
                new = edit(bodies[note_id])
                if new is None:
                    return False, "gone: the item isn't in the note any more (it was changed in Joplin)."
                bodies[note_id] = new
            order = [nid for nid in dict.fromkeys(nid for nid, _ in reversed(edits))
                     if bodies[nid] != notes[nid]["body"] and nid not in landed]
            if not order:
                return True, "already in Joplin" if landed else ""
            checks = [self._unchanged(notes[nid]) for nid in order]
            if None in checks:
                return False, "Couldn't read the note from Joplin."
            if not all(checks):
                continue  # a note changed while this change was worked out: start again from fresh copies
            written: List[str] = []
            for note_id in order:
                result = self._put(note_id, notes[note_id]["body"], bodies[note_id])
                if result == "landed":
                    written.append(note_id)
                    self._edits.append((note_id, notes[note_id].get("title", ""), notes[note_id]["body"],
                                        bodies[note_id]))
                    continue
                if result == "unknown":  # what landed and what may have: recognised on the retry
                    for nid in written + [note_id]:
                        self._sent()[nid] = _digest(bodies[nid])
                    return False, "Couldn't confirm the change with Joplin."
                # Half done: put back what was written, so a retry can't add the copy twice; but only where the
                # note still holds exactly what Thirties wrote (an edit made meanwhile is never written over). If
                # that can't be done, the change is parked (never retried) and the log shows the copy.
                undone = all(self._revert(nid, bodies[nid], notes[nid]["body"]) for nid in reversed(written))
                if not undone:
                    return False, "gone: half done (the copy was written, the original couldn't be taken out)."
                self._edits = [e for e in self._edits if e[0] not in written]
                if result == "refused":
                    return False, "Joplin didn't accept the change."
                break  # "changed": start again from fresh copies
            else:
                return True, ""
        return False, "The notes kept changing while Thirties wrote to them; it'll try again."

    # --- the undo verb's revert (verbs/undo_verb.py): a note put back only if it's still as the write left it ---

    def revert(self, note_id: str, written: str, original: str) -> bool:
        """Put a note back as it was, only if it still holds exactly what was written to it (logged)."""
        ok = self._revert(note_id, written, original)
        if ok:
            try:
                WriteLog(self.db).record({"op": "agent_undo", "note_id": note_id}, "", True, "", written, original,
                                         note_id=note_id)
            except Exception as e:
                logger.warning("Couldn't log the Joplin write: %s", e)
        return ok

    def _revert(self, note_id: str, written: str, original: str) -> bool:
        """Put a note back as it was, only if it still holds exactly what was written to it."""
        now = self.api.get_note(note_id, fields="id,body,updated_time")
        if not now or now.get("body") != written:
            return False
        return self._put(note_id, written, original) == "landed"

    def _apply(self, op: Dict[str, Any]) -> Tuple[bool, str]:
        notes = {str(op.get(k) or "") for k in ("note_id", "to_note_id") if op.get(k)}
        with _IN_FLIGHT_LOCK:
            for n in notes:
                _IN_FLIGHT[n] = _IN_FLIGHT.get(n, 0) + 1
        try:
            return self._apply_counted(op)
        finally:
            with _IN_FLIGHT_LOCK:
                for n in notes:
                    _IN_FLIGHT[n] = _IN_FLIGHT.get(n, 1) - 1

    def _apply_counted(self, op: Dict[str, Any]) -> Tuple[bool, str]:
        self._edits: List[Tuple[Optional[str], str, str, str]] = []
        self._op = op  # what it sent, if Joplin goes away mid-write, is kept on the change itself
        ok, msg = self._apply_op(op)
        try:  # one row per note changed (a move changes two)
            log = WriteLog(self.db)
            for note_id, title, before, after in self._edits or [(None, "", "", "")]:
                log.record(op, title or str(op.get("title", "")), ok, msg, before, after, note_id=note_id)
        except Exception as e:  # the log must never stop a write
            logger.warning("Couldn't log the Joplin write: %s", e)
        return ok, msg

    def _apply_op(self, op: Dict[str, Any]) -> Tuple[bool, str]:
        kind = op.get("op")
        if str(op.get("note_id", "")).startswith("media:"):  # a wishlist item, not a Joplin note
            return False, "gone: not a Joplin item."
        from thirties_core.list_reading import refused_text
        if refused_text(op) is not None:  # queued before the check on submit: never written, never retried
            logger.warning("Refused a queued Joplin change that would write an id as text: %s", kind)
            return False, "gone: not written: that text is an id, not the item's words."
        if kind == "complete":
            if op.get("is_checkbox_item"):
                def tick(body: str) -> Optional[str]:
                    # A retry after Joplin went away mid-write: if there's one open copy fewer than when it was
                    # first worked out, the tick landed; ticking "the first open copy" again would tick another.
                    now_open = open_copies(body, op["title"])
                    if "_open_before" in op and op.get("_sent") and now_open < op["_open_before"]:
                        return body
                    op.setdefault("_open_before", now_open)
                    return check_off(body, op["title"], op.get("occurrence", 0))
                return self._edit_body(op["note_id"], tick)
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            ok = self.api.update_note(op["note_id"], {"todo_completed": now_ms})
            return ok, "" if ok else "Joplin didn't accept the change."
        if kind == "add_task":
            if "place" in op:  # a section chosen by placement_lists: None (the end), "" (the top) or a heading
                from thirties_core.note_edits import insert_lines, safe_section

                def place(body: str):  # chosen without seeing the note (Joplin was closed): the safe section now
                    if op["place"] is None and op.get("safe"):
                        return safe_section(body, op.get("someday") or [])
                    return op["place"]
                return self._edit_body(op["note_id"], lambda b: insert_lines(b, [f"- [ ] {op['title'].strip()}"],
                                                                             place(b)))
            return self._edit_body(op["note_id"], lambda b: append_task(b, op["title"], op.get("section")))
        if kind == "remove":
            return self._edit_body(op["note_id"], lambda b: remove_item(b, op["title"], int(op.get("occurrence") or 0),
                                                                          op.get("state") or "any"))
        if kind == "untick_all":
            return self._edit_body(op["note_id"], untick_all)
        if kind == "agent_edit":  # a line change of the `lists` verb (verbs/line_edit.py), worked out on the note as it is now
            from thirties_core.verbs.line_edit import apply_edit
            return self._edit_body(op["note_id"], lambda b: apply_edit(op, b))
        if kind == "clear_ticked":
            return self._edit_body(op["note_id"], lambda b: clear_ticked(b, op.get("only")))
        if kind == "today_reset":
            return self._edit_body(op["note_id"], lambda b: today_reset(b, op.get("removes") or [],
                                                                         op.get("clear_only") or []))
        if kind == "break_down":
            return self._edit_body(op["note_id"], lambda b: insert_subtasks(b, op.get("parent_title"), op["steps"],
                                                                              op.get("occurrence", 0),
                                                                              op.get("ticked_too", False)))
        if kind in STRUCTURE_OPS:
            from thirties_core import note_ops
            return note_ops.apply(self, op)
        return False, f"gone: unknown operation {kind!r}"


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:20]


def complete_op(task) -> Dict[str, Any]:
    if task.is_checkbox_item:  # the occurrence: with the same text twice in a note, tick the right one
        # ``item``: which item it was, for the write log (a line the user rewords later is still that item)
        return {"op": "complete", "is_checkbox_item": True, "note_id": task.parent_note_id, "title": task.title,
                "occurrence": getattr(task, "occurrence", 0), "item": task.id}
    return {"op": "complete", "is_checkbox_item": False, "note_id": task.id, "title": task.title}


def break_down_op(task, steps: List[str]) -> Dict[str, Any]:
    if task.is_checkbox_item:
        return {"op": "break_down", "note_id": task.parent_note_id, "parent_title": task.title, "steps": steps}
    return {"op": "break_down", "note_id": task.id, "parent_title": None, "steps": steps}
