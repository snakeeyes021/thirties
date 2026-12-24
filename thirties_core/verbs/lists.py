"""The `lists` verb: one entry point for every change to the user's list notes.

ops: add, tick, untick, edit, remove, move, split, subtasks, new_list, regroup, set_role.

What this module does and doesn't do:

- A line is addressed by its stable id (`l:<16 hex>`, item_ids.py), a note by `n:<id>` or its exact title. There is no
  fuzzy matching and no reading of the user's words anywhere here.
- Notes whose role is `ignore` are never read, shown or written (the refusal never carries their contents). Notes
  whose role is `routine` are never written: they reset each morning, so `routine(op="set")` is the way to change one.
- Ticks, unticks, edits, moves, splits and subtasks on lines the user wrote run freely. Only *removing* a line the user
  wrote (or moving it into a Dropped note) needs `confirmed=true`; without it the call is refused with
  `needs_confirmation` and nothing changes. Who wrote a line is a data fact (provenance.py).
- Every line the app adds gets a `line_origin` row (provenance.mark_app_written), keyed by its stable item id.
- Every Joplin change goes through `ctx.writer_factory().submit(op)`; inside a verb call the writer hands it to the
  scope's StagingWriter, so a dry run writes nothing and a real run writes only after the database part commits.
- An edit, move or split also carries what the app keeps about the item (plan items, Today links, urgency, history,
  horizon plans and marks) to its new wording or note (`because: rekey`).

Joplin ops used: `agent_edit` (add_line, tick_line, untick_line, edit_line, remove_line) in a form both the staging
writer and the real writer's apply path read, and the structure ops `split`, `move`, `move_many`, `break_down` and
`create_list` (note_ops.py) for the multi-line changes.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.joplin_engine import CHECKBOX_REGEX, DONE_CHECKBOX_REGEX, HEADING_REGEX
from thirties_core.verbs import provenance
from thirties_core.verbs.envelope import (
    ERR_AMBIGUOUS_TITLE,
    ERR_BAD_ARGS,
    ERR_CHANGED_SINCE,
    ERR_NEEDS_CONFIRMATION,
    ERR_NOT_ALLOWED,
    ERR_NOTE_NOT_WRITABLE,
    ERR_UNKNOWN_ID,
    ERR_WOULD_CORRUPT_NOTE,
    VerbContext,
    VerbError,
    strip_prefix,
)
from thirties_core.verbs.scope import active_scope, active_staging_writer

logger = logging.getLogger(__name__)

# --- line helpers (pure) ---------------------------------------------------------------------------------------------

_BOX_RE = re.compile(r"^(\s*)([-*+])\s+\[([ xX])\]\s?(.*)$")
_BULLET_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_NUMBERED_RE = re.compile(r"^(\s*)(\d+[.)])\s+(.*)$")
_MARKUP_START_RE = re.compile(r"^\s*(#{1,6}\s|[-*+]\s|\d+[.)]\s)")
_DROPPED_TITLE_RE = re.compile(r"^\s*dropped\s+\d{4}-\d{2}\s*$", re.IGNORECASE)

ROUTINE_REFUSAL = "Routine notes reset each morning; use routine(op='set') to change a routine."
IGNORED_REFUSAL = "Ignored list; reading and writing are disabled for this note."


class _Bad(Exception):
    """A change that can't be made on the lines as they are (the reason is returned as the refusal)."""


def _lines(body: str) -> List[str]:
    return body.split("\n") if body else []


def _plain(text: str) -> str:
    """Plain text of a line with indent, bullet, and checkbox stripped."""
    text = str(text or "")
    for rx, group in ((_BOX_RE, 4), (_BULLET_RE, 3), (_NUMBERED_RE, 3)):
        m = rx.match(text)
        if m:
            return m.group(group).strip()
    return text.strip()


def _indent_of(text: str) -> str:
    return re.match(r"^\s*", text).group(0)


def _indent_unit(lines: List[str]) -> str:
    for line in lines:
        ind = _indent_of(line)
        if ind and line.strip():
            return "\t" if ind.startswith("\t") else ind
    return "    "


def _tick(text: str, on: bool) -> Optional[str]:
    m = _BOX_RE.match(text)
    if not m:
        return None
    return f"{m.group(1)}{m.group(2)} [{'x' if on else ' '}] {m.group(4)}".rstrip()


def _new_line(text: str, indent: str = "", checkbox: bool = True) -> str:
    text = str(text).rstrip("\n")
    if "\n" in text:
        raise _Bad("One line at a time: the text has a line break.")
    if _MARKUP_START_RE.match(text):
        return indent + text.lstrip()
    return f"{indent}- [ ] {text.strip()}" if checkbox else f"{indent}- {text.strip()}"


def _end(lines: List[str]) -> int:
    """The last line with words on it (-1 for an empty note)."""
    anchor = len(lines) - 1
    while anchor >= 0 and not lines[anchor].strip():
        anchor -= 1
    return anchor


def _change(verb: str, lines: List[str], i: int, op: Dict[str, Any]) -> List[str]:
    """`lines` with one change made at index `i` (for add_line: the line it goes after; -1 for the top)."""
    if verb == "add_line":
        indent = _indent_of(lines[i]) if i >= 0 and not lines[i].lstrip().startswith("#") else ""
        if op.get("nested") and i >= 0:
            indent += _indent_unit(lines)
        lines.insert(i + 1, _new_line(op["text"], indent, op.get("checkbox", True)))
    elif verb in ("tick_line", "untick_line"):
        changed = _tick(lines[i], verb == "tick_line")
        if changed is None:
            raise _Bad(f"Line {i + 1} has no checkbox: {lines[i]!r}.")
        lines[i] = changed
    elif verb == "edit_line":
        text, old = str(op["text"]), lines[i]
        if "\n" in text:
            raise _Bad("One line at a time: the text has a line break.")
        if _MARKUP_START_RE.match(text):
            lines[i] = _indent_of(old) + text.lstrip()
        else:  # the words change; the indent, bullet and box stay
            m = _BOX_RE.match(old)
            b = _BULLET_RE.match(old) or _NUMBERED_RE.match(old)
            if m:
                lines[i] = f"{m.group(1)}{m.group(2)} [{m.group(3)}] {text.strip()}"
            elif b:
                lines[i] = f"{b.group(1)}{b.group(2)} {text.strip()}"
            else:
                lines[i] = _indent_of(old) + text.strip()
    elif verb == "remove_line":
        del lines[i]
    else:
        raise _Bad(f"unknown change {verb!r}")
    if not any(line.strip() for line in lines):
        raise _Bad("Refusing to empty the entire note.")
    return lines


def _checklist(lines: List[str]) -> List[Tuple[int, str, bool]]:
    """(line index, words, ticked) for each checklist line, in the order item_ids.checklist_lines reads them."""
    out: List[Tuple[int, str, bool]] = []
    for i, line in enumerate(lines):
        m = CHECKBOX_REGEX.match(line)
        d = None if m else DONE_CHECKBOX_REGEX.match(line)
        if m or d:
            out.append((i, (m or d).group(2).strip(), bool(d)))
    return out


def _same(a: str, b: str) -> bool:
    return a.strip().lower() == b.strip().lower()


def _section_end(lines: List[str], name: str) -> int:
    """The index of the last line with words under the heading called `name` (the heading itself if it's empty)."""
    head = next((i for i, line in enumerate(lines)
                 if HEADING_REGEX.match(line) and _same(HEADING_REGEX.match(line).group(1), name)), None)
    if head is None:
        raise VerbError(ERR_BAD_ARGS, f"There's no section called {name!r} in that list.")
    end = head
    for j in range(head + 1, len(lines)):
        if HEADING_REGEX.match(lines[j]):
            break
        if lines[j].strip():
            end = j
    return end


def _section_arg(value: Any) -> Optional[str]:
    """A section for the structure ops: None (the end of the note), "" (the top) or a heading's name."""
    if value is None:
        return None
    text = str(value).strip()
    return "" if text.lower() in ("", "top") else text


def _one_line(text: str, what: str = "text") -> str:
    if "\n" in text or "\r" in text:
        raise VerbError(ERR_BAD_ARGS, f"One line at a time: the {what} has a line break.")
    if not text.strip():
        raise VerbError(ERR_BAD_ARGS, f"The {what} is empty.")
    return text


# --- bookkeeping shared with rest.py -----------------------------------------------------------------------------------

def captured_count() -> int:
    """How many database writes the active scope has captured so far (0 outside a scope)."""
    scope = active_scope()
    if scope is None:
        return 0
    try:
        return len(scope.captured_rows())
    except Exception:
        return 0


def tag_captured_since(n0: int, because: str) -> None:
    """Tag every item the database writes captured since `n0` with `because` (the reason shown in the report)."""
    scope = active_scope()
    if scope is None:
        return
    from thirties_core.verbs.report import BOOKKEEPING_TABLES, _table_kind
    try:
        rows = scope.captured_rows()[n0:]
    except Exception:
        return
    for r in rows:
        tbl = str(r["tbl"])
        if tbl in BOOKKEEPING_TABLES:
            continue
        try:
            pk = json.loads(r["pk"]) if r["pk"] else {}
            row = json.loads(r["after"] or r["before"] or "{}")
        except ValueError:
            continue
        if tbl == "spans":
            item = f"p:{pk.get('id') or row.get('id')}"
        else:
            item = _table_kind(tbl, pk, row)[1]
        scope.tag_reason(item, because)


# --- the run ---------------------------------------------------------------------------------------------------------

@dataclass
class _Line:
    ref: str
    item_id: str
    note: Dict[str, Any]
    idx: int
    raw: str
    text: str
    ticked: bool
    origin: str

    @property
    def note_id(self) -> str:
        return str(self.note["id"])


class _Run:
    def __init__(self, args: Dict[str, Any], ctx: VerbContext, undo_id: str, dry_run: bool) -> None:
        self.a = args
        self.ctx = ctx
        self.undo_id = undo_id
        self.dry_run = dry_run
        self.db = ctx.scheduler.state_db
        self.notes: List[str] = []
        self.not_done: List[Dict[str, Any]] = []
        self._catalog: Optional[List[Dict[str, Any]]] = None
        self._roles: Optional[Dict[str, Dict[str, str]]] = None
        self._said: set = set()

    # --- notes and lines ---

    def roles(self) -> Dict[str, Dict[str, str]]:
        if self._roles is None:
            from thirties_core.lists import ListCatalog
            self._roles = ListCatalog(self.db).roles()
        return self._roles

    def role_of(self, note_id: str) -> str:
        return str((self.roles().get(note_id) or {}).get("role") or "")

    def _all_notes(self) -> List[Dict[str, Any]]:
        if self._catalog is None:
            engine = self.ctx.joplin_engine
            if engine is None:
                raise VerbError(ERR_NOT_ALLOWED, "No lists are connected.")
            self._catalog = [dict(n) for n in (engine.fetch_active_notes() or [])]
        return self._catalog

    def visible_notes(self) -> List[Dict[str, Any]]:
        return [n for n in self._all_notes() if self.role_of(str(n.get("id"))) != "ignore"]

    def note_by_id(self, note_id: str) -> Dict[str, Any]:
        if self.role_of(note_id) == "ignore":
            raise VerbError(ERR_NOTE_NOT_WRITABLE, IGNORED_REFUSAL)
        for n in self._all_notes():
            if str(n.get("id")) == note_id:
                return n
        raise VerbError(ERR_UNKNOWN_ID, f"No list with id n:{note_id}.")

    def resolve_note(self, ref: str, *, must_exist: bool = True) -> Optional[Dict[str, Any]]:
        """`n:<id>` or an exact title (case-insensitive). With must_exist False: None when nothing matches."""
        prefix, raw = strip_prefix(str(ref or ""))
        if prefix == "n":
            return self.note_by_id(raw.strip())
        key = str(ref or "").strip()
        if any(str(n.get("id")) == key for n in self._all_notes()):
            return self.note_by_id(key)
        found = [n for n in self.visible_notes() if _same(str(n.get("title") or ""), key)]
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            raise VerbError(ERR_AMBIGUOUS_TITLE, f"More than one list is called {ref!r}; pass its n:<id>.",
                            candidates=[{"id": f"n:{n['id']}", "title": n.get("title", ""),
                                         "notebook": n.get("source_notebook", "")} for n in found[:5]])
        # an ignored note is never named, not even in a refusal that says it exists
        if any(_same(str(n.get("title") or ""), key) and self.role_of(str(n.get("id"))) == "ignore"
               for n in self._all_notes()):
            raise VerbError(ERR_NOTE_NOT_WRITABLE, IGNORED_REFUSAL)
        if not must_exist:
            return None
        raise VerbError(ERR_UNKNOWN_ID, f"No list called {ref!r}.",
                        candidates=[{"id": f"n:{n['id']}", "title": n.get("title", "")}
                                    for n in self.visible_notes()[:5]])

    def writable(self, note: Dict[str, Any]) -> Dict[str, Any]:
        if self.role_of(str(note["id"])) == "routine":
            raise VerbError(ERR_NOTE_NOT_WRITABLE, ROUTINE_REFUSAL)
        return note

    def body_of(self, note: Dict[str, Any]) -> str:
        """The note as the next write will see it: what this call already staged, else the live (or cached) text."""
        staging = active_staging_writer()
        if staging is not None:
            title, body = staging._load_note(str(note["id"]))
            if title or body:
                return body
        return str(note.get("body") or "")

    def lines_of(self, note: Dict[str, Any]) -> List[str]:
        self._waiting_note(note)
        return _lines(self.body_of(note))

    def _waiting_note(self, note: Dict[str, Any]) -> None:
        key = f"waiting:{note['id']}"
        if key in self._said:
            return
        self._said.add(key)
        try:
            for row in self.db.outbox_pending():
                op = json.loads(row["op"])
                if isinstance(op, dict) and op.get("note_id") == note["id"]:
                    self.notes.append(f"Earlier edits to {note.get('title') or 'that list'} are still queued; "
                                      "this edit targets the current Joplin snapshot.")
                    return
        except Exception:
            return

    def _ids_by_index(self, note_id: str, lines: List[str]) -> Dict[int, str]:
        """Line index -> stable item id for a note's checklist lines, when the id table matches the note's lines."""
        try:
            with self.db._get_connection() as conn:
                rows = conn.execute("SELECT id, text, pos FROM item_ids WHERE note_id = ? AND state = 'live' "
                                    "ORDER BY pos", (note_id,)).fetchall()
        except Exception:
            return {}
        cl = _checklist(lines)
        if len(rows) != len(cl):
            return {}
        out: Dict[int, str] = {}
        for (i, text, _), r in zip(cl, rows):
            if _same(text, str(r["text"])):
                out[i] = str(r["id"])
        return out

    def line(self, ref: Any, expect: Optional[str] = None) -> _Line:
        prefix, raw = strip_prefix(str(ref or ""))
        if prefix not in ("l", ""):
            raise VerbError(ERR_BAD_ARGS, f"{ref!r} is not a list line id (l:<id>).")
        try:
            from thirties_core.item_ids import ItemIds
            ids_store = ItemIds(self.db)  # makes sure the id table exists
            ids_store.follow(self.visible_notes())
            with self.db._get_connection() as conn:
                row = conn.execute("SELECT note_id, text, done, pos FROM item_ids WHERE id = ? AND state = 'live'",
                                   (raw,)).fetchone()
        except Exception:
            row = None
        if row is None:
            raise VerbError(ERR_UNKNOWN_ID, f"No list line {ref!r}.")
        note = self.note_by_id(str(row["note_id"]))
        lines = self.lines_of(note)
        cl = _checklist(lines)
        want = str(row["text"])
        hit = None
        pos = int(row["pos"])
        if 0 <= pos < len(cl) and cl[pos][1] == want:
            hit = cl[pos]
        else:
            same = [c for c in cl if _same(c[1], want)]
            if len(same) != 1:
                same = [c for c in same if c[2] == bool(row["done"])]
            if len(same) == 1:
                hit = same[0]
        if hit is None:
            raise VerbError(ERR_CHANGED_SINCE, f"{ref} is no longer where it was in {note.get('title') or 'its list'}; "
                                               "look at the list again.")
        idx, text, ticked = hit
        ln = _Line(f"l:{raw}", raw, note, idx, lines[idx], text, ticked,
                   provenance.origin_of(self.db, raw, str(note["id"]), text))
        if expect is not None:
            self._check_expect(ln, expect)
        return ln

    @staticmethod
    def _check_expect(ln: _Line, expect: str) -> None:
        want = _plain(expect)
        shown = want
        try:
            from thirties_core.privacy import SHIELD
            shown = SHIELD.redact(ln.text)
        except Exception:
            pass
        if want not in (ln.text, shown) and not _same(want, ln.text):
            raise VerbError(ERR_CHANGED_SINCE, f"{ln.ref} now reads {ln.text!r}, not {expect!r}. Look at the list "
                                               "again.")

    # --- writing ---

    def submit(self, op: Dict[str, Any]) -> None:
        writer = self.ctx.writer_factory() if self.ctx.writer_factory else None
        if writer is None or not getattr(writer, "allowed", False):
            raise VerbError(ERR_NOT_ALLOWED, "Thirties isn't allowed to change the lists on this device "
                                             "(Preferences › Tasks).")
        try:
            state, msg = writer.submit(op)
        except VerbError:
            raise
        if state == "not_allowed":
            raise VerbError(ERR_NOT_ALLOWED, msg or "Thirties isn't allowed to change the lists on this device.")
        if state == "failed":
            raise VerbError(ERR_WOULD_CORRUPT_NOTE, msg or "The change didn't go through.")
        if state == "queued" and msg:
            self.notes.append(msg)

    @staticmethod
    def agent_op(verb: str, note: Dict[str, Any], lines: List[str], i: int, **fields: Any) -> Dict[str, Any]:
        """An `agent_edit` op in both dialects: `line_index` (0-based) for the staging writer, `line` (1-based) with
        `_expect` for the real writer, which finds the line again by number and wording when it delivers."""
        op: Dict[str, Any] = {"op": "agent_edit", "verb": verb, "note_id": note["id"],
                              "title": note.get("title", ""), "line_index": i, "line": i + 1,
                              "_expect": lines[i] if 0 <= i < len(lines) else ""}
        op.update(fields)
        return op

    def reserve(self, note_id: str, text: str) -> str:
        from thirties_core.item_ids import new_line_id
        return new_line_id(self.db, note_id, text)

    def mark_app(self, item_id: str, note_id: str, text: str) -> None:
        provenance.mark_app_written(self.db, item_id, note_id, text, self.undo_id)

    def rekey(self, item_id: str, new_title: str, note: Dict[str, Any]) -> None:
        """What the app keeps about an item follows it to its new wording or note (list_tools._rekey_rows)."""
        from thirties_core.item_ids import keep_id
        from thirties_core.list_tools import _rekey_rows
        n0 = captured_count()
        keep_id(self.db, str(note["id"]), new_title, item_id)
        with self.db._get_connection() as conn:
            _rekey_rows(conn, SimpleNamespace(id=item_id, title=new_title), item_id, new_title, str(note["id"]),
                        str(note.get("title") or ""))
        tag_captured_since(n0, "rekey")

    def say_user(self, ln: _Line, what: str) -> None:
        if ln.origin == "user":
            self.notes.append(f"{what} a line the user wrote ({ln.ref or 'a nested line'}).")

    def need(self, name: str) -> Any:
        value = self.a.get(name)
        if value in (None, "", []):
            raise VerbError(ERR_BAD_ARGS, f"lists(op={self.a['op']!r}) requires {name!r}.")
        return value

    def confirm_removal(self, lines: List[_Line], why: str = "removing a line the user wrote") -> None:
        """Refuse unless confirmed, when any of `lines` was written by the user. Nothing is written first."""
        mine = [ln for ln in lines if ln.origin == "user"]
        if mine and not self.a.get("confirmed"):
            raise VerbError(
                ERR_NEEDS_CONFIRMATION,
                "User-authored line requires confirmation before removal; ask and retry with confirmed=true.",
                needs_confirmation={"why": why, "lines": [
                    {"id": ln.ref, "note": str(ln.note.get("title") or ""), "text": ln.text, "origin": "user"}
                    for ln in mine]},
            )

    # --- the Today copy of a line ---

    def today_id(self) -> str:
        return next((nid for nid, r in self.roles().items() if r.get("role") == "today"), "")

    def twin_tick(self, ln: _Line, on: bool) -> None:
        """A line that has a copy on the Today note (or is one) is ticked together with it."""
        today = self.today_id()
        if not today:
            return
        try:
            from thirties_core.today import TodayLinks
            links = TodayLinks(self.db)
            if ln.note_id != today:
                title = links.today_title_of(ln.item_id)
                if not title:
                    return
                note = self.note_by_id(today)
                lines = self.lines_of(note)
                hit = next((i for i, t, _ in _checklist(lines) if _same(t, title)), None)
            else:
                home = links.home_of(ln.text)
                if not home:
                    return
                twin = self.line(f"l:{home['home_id']}")
                note, lines, hit = twin.note, self.lines_of(twin.note), twin.idx
        except VerbError:
            return
        except Exception as e:
            logger.debug("No twin ticked: %s", e)
            return
        if hit is None or self.role_of(str(note["id"])) == "routine":
            return
        new = _tick(lines[hit], on)
        if new is None or new == lines[hit].rstrip():
            return
        scope = active_scope()
        if scope is not None and str(note["id"]) != ln.note_id:
            scope.tag_reason(f"n:{note['id']}", "today_copy")
        self.submit(self.agent_op("tick_line" if on else "untick_line", note, lines, hit))
        self.notes.append(f"Also {'ticked' if on else 'unticked'} its copy in {note.get('title') or 'the other list'}.")

    # --- ops ---

    def op_add(self) -> None:
        a = self.a
        text = _one_line(str(self.need("text")))
        anchor = self.line(a["after_line"]) if a.get("after_line") else None
        if a.get("note"):
            note = self.resolve_note(a["note"])
            if anchor is not None and anchor.note_id != str(note["id"]):
                raise VerbError(ERR_BAD_ARGS, "after_line is not in that note.")
        elif anchor is not None:
            note = anchor.note
        else:
            raise VerbError(ERR_BAD_ARGS, "lists(op='add') needs 'note' (or after_line).")
        self.writable(note)
        lines = self.lines_of(note)
        if anchor is not None:
            i = anchor.idx
        elif a.get("section"):
            i = _section_end(lines, str(a["section"]))
        else:
            i = _end(lines)
        nested = bool(a.get("nested"))
        checkbox = a.get("checkbox", True) is not False
        try:
            formed = _change("add_line", list(lines), i, {"text": text, "nested": nested, "checkbox": checkbox})[i + 1]
        except _Bad as e:
            raise VerbError(ERR_BAD_ARGS, str(e)) from e
        plain = _plain(formed)
        item_id = self.reserve(str(note["id"]), plain)
        self.submit(self.agent_op(
            "add_line", note, lines, i, text=formed, after_index=i, after_line=i + 1,
            _anchor=lines[i] if i >= 0 else None, nested=nested, checkbox=checkbox))
        self.mark_app(item_id, str(note["id"]), plain)
        if checkbox:
            self.twin_link(note, item_id, plain)

    def twin_link(self, note: Dict[str, Any], item_id: str, text: str) -> None:
        """A line added to a list while the same one is open on the Today note is that item's copy: link them."""
        today, note_id = self.today_id(), str(note["id"])
        if not today or note_id == today or self.role_of(note_id) == "routine":
            return
        from thirties_core.verbs.plan import has_open_line, link_today_twin
        if has_open_line(self.ctx, today, text):
            link_today_twin(self.ctx, text, item_id, note_id, str(note.get("title") or ""), text)

    def _set_tick(self, on: bool) -> None:
        ln = self.line(self.need("line"), self.a.get("expect"))
        note = self.writable(ln.note)
        lines = self.lines_of(note)
        verb = "tick_line" if on else "untick_line"
        try:
            new = _change(verb, list(lines), ln.idx, {})[ln.idx]
        except _Bad as e:
            raise VerbError(ERR_BAD_ARGS, str(e)) from e
        if new == lines[ln.idx].rstrip() or ln.ticked == on:
            self.notes.append(f"{ln.ref} was already {'ticked' if on else 'unticked'}.")
        else:
            self.submit(self.agent_op(verb, note, lines, ln.idx))
            self.say_user(ln, "Ticked" if on else "Unticked")
        self.twin_tick(ln, on)

    def op_tick(self) -> None:
        self._set_tick(True)

    def op_untick(self) -> None:
        self._set_tick(False)

    def op_edit(self) -> None:
        text = _one_line(str(self.need("text")))
        ln = self.line(self.need("line"), self.a.get("expect"))
        note = self.writable(ln.note)
        lines = self.lines_of(note)
        new_text = text
        if not _MARKUP_START_RE.match(text):  # a private item the model saw shortened keeps its hidden detail
            try:
                from thirties_core.privacy import SHIELD
                new_text = SHIELD.keep_hidden(_plain(lines[ln.idx]), text)
            except Exception as e:
                logger.debug("keep_hidden unavailable: %s", e)
        try:
            formed = _change("edit_line", list(lines), ln.idx, {"text": new_text})[ln.idx]
        except _Bad as e:
            raise VerbError(ERR_BAD_ARGS, str(e)) from e
        if formed == lines[ln.idx]:
            self.notes.append(f"{ln.ref} already reads that way.")
            return
        new_plain = _plain(formed)
        self.submit(self.agent_op("edit_line", note, lines, ln.idx, text=formed))
        self.say_user(ln, "Reworded")
        self.rekey(ln.item_id, new_plain, note)
        if ln.origin == "app":  # the app's own line, reworded by the app, stays the app's
            self.mark_app(ln.item_id, ln.note_id, new_plain)

    def _block(self, ln: _Line, lines: List[str]) -> List[int]:
        from thirties_core import note_edits as ne
        end = ne.item_end(lines, ln.idx)
        while end - 1 > ln.idx and not lines[end - 1].strip():
            end -= 1
        return list(range(ln.idx, end))

    def op_remove(self) -> None:
        ln = self.line(self.need("line"), self.a.get("expect"))
        note = self.writable(ln.note)
        lines = self.lines_of(note)
        block = self._block(ln, lines)
        ids = self._ids_by_index(ln.note_id, lines)
        members: List[_Line] = [ln]
        for j in block[1:]:
            m = CHECKBOX_REGEX.match(lines[j]) or DONE_CHECKBOX_REGEX.match(lines[j])
            if m:
                text = m.group(2).strip()
                iid = ids.get(j, "")
                members.append(_Line(f"l:{iid}" if iid else "", iid, note, j, lines[j], text,
                                     bool(DONE_CHECKBOX_REGEX.match(lines[j])),
                                     provenance.origin_of(self.db, iid, ln.note_id, text)))
        self.confirm_removal(members)
        rest = [k for k, line in enumerate(lines) if k not in set(block) and line.strip()]
        if not rest:
            raise VerbError(ERR_WOULD_CORRUPT_NOTE, "Refusing to empty the entire note.")
        for j in reversed(block):  # bottom up, so each index is still where it was
            self.submit(self.agent_op("remove_line", note, lines, j))
        if len(block) > 1:
            self.notes.append(f"Also removed the {len(block) - 1} line(s) nested under it.")
        for m in members:
            self.say_user(m, "Removed")

    def _occurrence(self, lines: List[str], ln: _Line) -> int:
        """Which copy of its wording this line is, counted the way the structure ops count (note_edits.find_item)."""
        cl = _checklist(lines)
        same_state = [i for i, t, d in cl if _same(t, ln.text) and d == ln.ticked]
        if ln.ticked and any(_same(t, ln.text) and not d for _, t, d in cl):
            raise VerbError(ERR_AMBIGUOUS_TITLE,
                            f"{ln.ref} is ticked and an open line with the same words is in that list, so the "
                            "structure change can't tell them apart. Reword or untick one first.")
        return same_state.index(ln.idx)

    def op_move(self) -> None:
        ln = self.line(self.need("line"), self.a.get("expect"))
        src = self.writable(ln.note)
        to_ref = self.a.get("to_note")
        target = self.writable(self.resolve_note(to_ref)) if to_ref else src
        section = _section_arg(self.a.get("to_section"))
        if str(target["id"]) == str(src["id"]) and section is None:
            raise VerbError(ERR_BAD_ARGS, "Say which section to move it to (to_section), or a different list "
                                          "(to_note).")
        lines = self.lines_of(src)
        if _DROPPED_TITLE_RE.match(str(target.get("title") or "")) and str(target["id"]) != str(src["id"]):
            members = [ln]
            ids = self._ids_by_index(ln.note_id, lines)
            for j in self._block(ln, lines)[1:]:
                m = CHECKBOX_REGEX.match(lines[j]) or DONE_CHECKBOX_REGEX.match(lines[j])
                if m:
                    members.append(_Line("", ids.get(j, ""), src, j, lines[j], m.group(2).strip(), False,
                                         provenance.origin_of(self.db, ids.get(j, ""), ln.note_id, m.group(2).strip())))
            self.confirm_removal(members, "moving a line the user wrote into a Dropped note")
        occ = self._occurrence(lines, ln)
        op = {"op": "move", "note_id": src["id"], "title": ln.text, "occurrence": occ,
              "to_note_id": target["id"], "section": section, "ticked_too": True, "open_only": not ln.ticked,
              "reason": ""}
        self.submit(op)
        self.say_user(ln, "Moved")
        self.rekey(ln.item_id, ln.text, target)

    def op_split(self) -> None:
        ln = self.line(self.need("line"), self.a.get("expect"))
        note = self.writable(ln.note)
        parts = [_one_line(str(p), "part").strip() for p in self.need("parts")]
        if len(parts) < 2:
            raise VerbError(ERR_BAD_ARGS, "Split it into at least two lines.")
        lines = self.lines_of(note)
        first = parts[0]
        if not _MARKUP_START_RE.match(first):
            try:
                from thirties_core.privacy import SHIELD
                first = SHIELD.keep_hidden(ln.text, first)
            except Exception as e:
                logger.debug("keep_hidden unavailable: %s", e)
        parts = [first] + parts[1:]
        occ = self._occurrence(lines, ln)
        new_ids = [(self.reserve(ln.note_id, p), p) for p in parts[1:]]
        self.submit({"op": "split", "note_id": note["id"], "title": ln.text, "parts": parts, "occurrence": occ,
                     "open_only": not ln.ticked})
        self.say_user(ln, "Split")
        self.rekey(ln.item_id, parts[0], note)
        for iid, text in new_ids:
            self.mark_app(iid, ln.note_id, text)

    def op_subtasks(self) -> None:
        ln = self.line(self.need("line"), self.a.get("expect"))
        note = self.writable(ln.note)
        steps = [_one_line(str(s), "step").strip() for s in self.need("steps")]
        lines = self.lines_of(note)
        occ = sum(1 for i, t, _ in _checklist(lines) if i < ln.idx and t == ln.text)
        new_ids = [(self.reserve(ln.note_id, s), s) for s in steps]
        self.submit({"op": "break_down", "note_id": note["id"], "parent_title": ln.text, "steps": steps,
                     "occurrence": occ, "ticked_too": True})
        self.say_user(ln, "Added steps under")
        for iid, text in new_ids:
            self.mark_app(iid, ln.note_id, text)

    def _notebook_for(self, *notes: Optional[Dict[str, Any]]) -> str:
        for n in notes:
            if n and n.get("source_notebook"):
                return str(n["source_notebook"])
        today = self.today_id()
        for n in self.visible_notes():
            if str(n.get("id")) == today and n.get("source_notebook"):
                return str(n["source_notebook"])
        for n in self.visible_notes():
            if n.get("source_notebook"):
                return str(n["source_notebook"])
        raise VerbError(ERR_BAD_ARGS, "Give 'note' (an existing list to make the new one beside).")

    def _new_note_notes(self, title: str, role: str) -> None:
        self.notes.append(f"New list {title!r} will be made by Joplin; its id exists only once Joplin has written it, "
                          f"so its role ({role}) and which of its lines are the app's are not recorded yet.")

    def op_new_list(self) -> None:
        a = self.a
        title = re.sub(r"\s+", " ", str(self.need("title"))).strip()
        role = str(a.get("role") or "list")
        if self.resolve_note(title, must_exist=False) is not None:
            raise VerbError(ERR_BAD_ARGS, f"There's already a list called {title!r}.")
        beside = self.resolve_note(a["note"]) if a.get("note") else None
        if a.get("items"):  # existing lines go into the new note: a regroup into a new note
            self.a = {**a, "to_note": None, "title": title}
            self._regroup(new_title=title, role=role)
            return
        entries = [_one_line(str(s)).strip() for s in (a.get("steps") or [])]
        notebook = self._notebook_for(beside)
        self.submit({"op": "create_list", "title": title, "notebook": notebook, "items": entries})
        self._new_note_notes(title, role)

    def op_regroup(self) -> None:
        a = self.a
        to_ref = a.get("to_note")
        title = str(a.get("title") or "").strip()
        target = None
        new_title = ""
        if to_ref:
            target = self.resolve_note(str(to_ref), must_exist=False)
            if target is None:
                if strip_prefix(str(to_ref))[0] == "n":
                    raise VerbError(ERR_UNKNOWN_ID, f"No list with id {to_ref!r}.")
                new_title = str(to_ref).strip()  # not an existing list: the name of a new one
        elif title:
            target = self.resolve_note(title, must_exist=False)
            if target is None:
                new_title = title
        else:
            raise VerbError(ERR_BAD_ARGS, "lists(op='regroup') needs 'to_note' (an existing list, or the name of a "
                                          "new one).")
        self._regroup(target=target, new_title=new_title, role=str(a.get("role") or "list"))

    def _regroup(self, target: Optional[Dict[str, Any]] = None, new_title: str = "", role: str = "list") -> None:
        refs = self.a.get("items") or []
        if not refs:
            raise VerbError(ERR_BAD_ARGS, "lists(op='regroup') needs 'items'.")
        if target is not None:
            self.writable(target)
        section = _section_arg(self.a.get("to_section"))
        found = [self.line(r) for r in refs]
        by_note: Dict[str, List[_Line]] = {}
        for ln in found:
            self.writable(ln.note)
            if ln.ticked:
                raise VerbError(ERR_BAD_ARGS, f"{ln.ref} is ticked; only open lines are regrouped.")
            if target is not None and ln.note_id == str(target["id"]):
                raise VerbError(ERR_BAD_ARGS, f"{ln.ref} is already in that list.")
            by_note.setdefault(ln.note_id, []).append(ln)
        if target is None and len(by_note) > 1:
            raise VerbError(ERR_BAD_ARGS, "Building a fresh list requires all source lines from one note.")
        if target is not None and _DROPPED_TITLE_RE.match(str(target.get("title") or "")):
            self.confirm_removal(found, "moving a line the user wrote into a Dropped note")
        for note_id, group in by_note.items():
            src = group[0].note
            lines = self.lines_of(src)
            op: Dict[str, Any] = {"op": "move_many", "note_id": src["id"], "title": src.get("title", ""),
                                  "items": [{"title": ln.text, "occurrence": self._occurrence(lines, ln)}
                                            for ln in group]}
            if target is not None:
                op["to_note_id"] = target["id"]
                op["section"] = section
            else:
                op["new_title"] = new_title
            self.submit(op)
            for ln in group:
                self.say_user(ln, "Moved")
                if target is not None:
                    self.rekey(ln.item_id, ln.text, target)
        if target is None:
            self._new_note_notes(new_title, role)

    def op_set_role(self) -> None:
        note = self.resolve_note(str(self.need("note")))
        role = str(self.need("role"))
        from thirties_core.lists import ListCatalog
        ListCatalog(self.db).set_role(str(note["id"]), role, str(note.get("title") or ""), source="user")


def v_lists(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    run = _Run(args, ctx, undo_id, dry_run)
    handler = getattr(run, f"op_{args['op']}", None)
    if handler is None:
        raise VerbError(ERR_BAD_ARGS, f"Unknown lists op {args.get('op')!r}.")
    handler()
    return {"notes": run.notes, "extra_conflicts": [], "not_done": run.not_done}


__all__ = ["v_lists", "captured_count", "tag_captured_since"]
