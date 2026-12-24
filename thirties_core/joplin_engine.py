"""Joplin ingestion and synchronization engine.

Performs read-only SQLite extraction directly from Joplin's local database
and executes mutations exclusively through Joplin's Local Data API.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.config import JoplinConfig, ThirtiesConfig
from thirties_core.models import TaskItem

logger = logging.getLogger(__name__)

CHECKBOX_REGEX = re.compile(r"^([ \t]*)-\s*\[ \]\s+(.+)$")
DONE_CHECKBOX_REGEX = re.compile(r"^([ \t]*)-\s*\[[xX]\]\s+(.+)$")
HEADING_REGEX = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")


def _indent_width(prefix: str) -> int:
    return len(prefix.replace("\t", "    "))


def item_id(note_id: str, text: str, occurrence: int = 0) -> str:
    """A checklist item's id: its note, its text, and which open copy of that text it is."""
    return hashlib.sha256(f"{note_id}|{text}|{occurrence}".encode("utf-8")).hexdigest()[:16]


def checklist_tasks(note_id: str, note_title: str, notebook: str, body: str,
                    someday_sections: List[str], ids: Optional[List[str]] = None) -> List[TaskItem]:
    """Open checklist items in a note body, with heading, nesting and someday context, each read by
    list_reading.py (what kind of line it is, its name and notes, its state, its parents).

    Only lines that can stand for something are items: entries, group labels, questions and links (the last three
    are never offered; see list_reading.offerable). An empty checkbox and a condition or fact written as a checkbox
    under another line aren't items: a condition is a note on its parent.

    ``ids``: the id of each checklist line, open and ticked, in order, as Thirties' id table follows them
    (item_ids.py: they follow rewording and moves). Without it (a bare read, tests), an item's id is the old hash
    of its note, text and open-copy number.
    """
    from thirties_core.list_reading import CONDITION, PLACEHOLDER, apply_line, read_note
    reading = read_note(body, someday_sections)
    tasks: List[TaskItem] = []
    someday = {s.strip().lower() for s in someday_sections}
    seen: Dict[str, int] = {}
    line_ids: Dict[int, str] = {}   # checklist line -> its item's id, for the open lines kept as items
    line_someday: Dict[int, bool] = {}
    for ln in reading.lines:
        par = ln.parent
        is_someday = ln.heading.lower() in someday or (par is not None and line_someday.get(par, False))
        line_someday[ln.index] = is_someday
        if ln.ticked:
            continue
        text = ln.text
        n = seen.get(text, 0)
        seen[text] = n + 1
        task_id = ids[ln.box] if ids is not None and 0 <= ln.box < len(ids) else item_id(note_id, text, n)
        if ln.kind in (PLACEHOLDER, CONDITION):
            continue
        task = TaskItem(
            id=task_id,
            occurrence=n,
            source_notebook=notebook,
            title=text,
            is_checkbox_item=True,
            parent_note_title=note_title,
            parent_note_id=note_id,
            section=ln.heading,
            parent_task_id=line_ids.get(par) if par is not None else None,
            someday=is_someday,
        )
        apply_line(task, ln, reading)
        tasks.append(task)
        line_ids[ln.index] = task_id
    return tasks

JOPLIN_EXTRACTION_QUERY = """
WITH RECURSIVE live_folders AS (
    SELECT id, parent_id, title 
    FROM folders 
    WHERE deleted_time = 0 
      AND id NOT IN (SELECT item_id FROM deleted_items WHERE item_type = 2)
),
archive_ids AS (
    SELECT id FROM live_folders WHERE title = 'Archive'
    UNION ALL
    SELECT f.id FROM live_folders f JOIN archive_ids a ON f.parent_id = a.id
),
folder_paths AS (
    SELECT id, title, title AS full_path 
    FROM live_folders 
    WHERE (parent_id = '' OR parent_id IS NULL) 
      AND id NOT IN (SELECT id FROM archive_ids)
    UNION ALL
    SELECT f.id, f.title, fp.full_path || ' > ' || f.title 
    FROM live_folders f 
    JOIN folder_paths fp ON f.parent_id = fp.id 
    WHERE f.id NOT IN (SELECT id FROM archive_ids)
)
SELECT 
    n.id,
    fp.full_path, 
    n.title, 
    n.body,
    n.is_todo,
    n.todo_completed,
    n.todo_due
FROM notes n 
JOIN folder_paths fp ON n.parent_id = fp.id 
WHERE n.deleted_time = 0 
  AND n.id NOT IN (SELECT item_id FROM deleted_items WHERE item_type = 1) 
  AND n.is_conflict = 0 
  AND n.encryption_applied = 0 
ORDER BY fp.full_path, n.title;
"""


class JoplinAPIClient:
    """Client for Joplin Local Data API (http://127.0.0.1:41184)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 41184, token: str = "") -> None:
        self.base_url = f"http://{host}:{port}"
        self.token = token

    def _build_url(self, endpoint: str, query_params: Optional[Dict[str, Any]] = None) -> str:
        params = {"token": self.token}
        if query_params:
            params.update(query_params)
        return f"{self.base_url}{endpoint}?{urllib.parse.urlencode(params)}"

    def ping(self) -> bool:
        """Check if Joplin Local API is running and reachable."""
        url = self._build_url("/ping")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Thirties/0.1"})
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                return resp.status == 200 and resp.read().decode("utf-8").strip() == "JoplinClipperServer"
        except Exception:
            return False

    def get_note(self, note_id: str, fields: str = "id,title,body,updated_time") -> Optional[Dict[str, Any]]:
        """Fetch a note's current live state."""
        url = self._build_url(f"/notes/{note_id}", {"fields": fields})
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Thirties/0.1"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            logger.warning("Failed to fetch Joplin note %s: %s", note_id, e)
        return None

    def update_note(self, note_id: str, data: Dict[str, Any]) -> bool:
        """Update note attributes via PUT /notes/{id}."""
        url = self._build_url(f"/notes/{note_id}")
        payload = json.dumps(data).encode("utf-8")
        try:
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json", "User-Agent": "Thirties/0.1"},
                method="PUT",
            )
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                return resp.status in (200, 204)
        except Exception as e:
            logger.error("Failed to update Joplin note %s: %s", note_id, e)
            return False

    def get_folders(self) -> List[Dict[str, Any]]:
        """List folders from Joplin Local API."""
        url = self._build_url("/folders", {"fields": "id,title,parent_id"})
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Thirties/0.1"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    return data.get("items", data) if isinstance(data, dict) else data
        except Exception as e:
            logger.warning("Failed to fetch Joplin folders: %s", e)
        return []

    def get_folder_notes(self, folder_id: str) -> List[Dict[str, Any]]:
        """The notes in a folder (id and title), via GET /folders/{id}/notes."""
        url = self._build_url(f"/folders/{folder_id}/notes", {"fields": "id,title,parent_id", "limit": 100})
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Thirties/0.1"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    return data.get("items", data) if isinstance(data, dict) else data
        except Exception as e:
            logger.warning("Failed to list the notes of Joplin folder %s: %s", folder_id, e)
        return []

    def create_folder(self, title: str, parent_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Create a folder via POST /folders."""
        url = self._build_url("/folders")
        payload = {"title": title}
        if parent_id:
            payload["parent_id"] = parent_id
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "Thirties/0.1"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                if resp.status in (200, 201):
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            logger.error("Failed to create Joplin folder '%s': %s", title, e)
        return None

    def search_notes(self, query: str, fields: str = "id,title,parent_id,updated_time") -> List[Dict[str, Any]]:
        """Search notes via GET /search."""
        url = self._build_url("/search", {"query": query, "type": "note", "fields": fields})
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Thirties/0.1"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    return data.get("items", data) if isinstance(data, dict) else data
        except Exception as e:
            logger.warning("Failed to search Joplin notes for '%s': %s", query, e)
        return []

    def create_note(self, title: str, body: str, parent_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Create a note via POST /notes."""
        url = self._build_url("/notes")
        payload: Dict[str, Any] = {"title": title, "body": body}
        if parent_id:
            payload["parent_id"] = parent_id
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "Thirties/0.1"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                if resp.status in (200, 201):
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            logger.error("Failed to create Joplin note '%s': %s", title, e)
        return None



class JoplinEngine:
    """The first ``connectors.TaskSource``: reads Joplin's SQLite database; writes go through its Data API."""

    def __init__(self, config: Optional[ThirtiesConfig] = None) -> None:
        self.config = config or ThirtiesConfig()
        self.joplin_cfg: JoplinConfig = self.config.joplin
        # The desktop app's Data API; with the sync peer on, a router to the desktop app or the peer, whichever is
        # live (joplin_peer.py). Reads below go through config.resolve_joplin_db_path, which picks the same way.
        from thirties_core.joplin_peer import api_client_for
        self.api_client = api_client_for(self.config)
        self.ids = None  # Thirties' id table (item_ids.py), once a state database is known: use_ids

    def use_ids(self, db) -> None:
        """Give items the ids Thirties' table follows through edits and moves, instead of hashing wording."""
        if db is not None and (self.ids is None or self.ids.db is not db):
            from thirties_core.item_ids import ItemIds
            self.ids = ItemIds(db)

    def _open_db(self, db_path: Path) -> sqlite3.Connection:
        """Open SQLite database in immutable read-only mode with timeout."""
        uri = f"file:{db_path.resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def fetch_tasks(self, db_path: Optional[Path] = None) -> List[TaskItem]:
        """Extract candidate tasks from Joplin SQLite database."""
        path = db_path or self.config.resolve_joplin_db_path()
        if not path or not path.is_file():
            logger.info("Joplin database not found at %s", path)
            return []

        tasks: List[TaskItem] = []
        try:
            with self._open_db(path) as conn:
                cursor = conn.cursor()
                cursor.execute(JOPLIN_EXTRACTION_QUERY)
                rows = cursor.fetchall()
        except sqlite3.Error as e:
            logger.error("Failed reading Joplin SQLite: %s", e)
            return []

        allowed_notebooks = self.joplin_cfg.allowed_notebooks
        whitelist_notes = self.joplin_cfg.whitelist_notes

        kept = []
        for row in rows:
            full_path = row["full_path"]
            # Filter by the chosen notebooks (none chosen: all but the excluded ones)
            excluded = any(full_path == nb or full_path.startswith(f"{nb} >") for nb in self.joplin_cfg.excluded_notebooks)
            is_allowed_notebook = not excluded and (not allowed_notebooks or any(
                full_path == nb or full_path.startswith(f"{nb} >")
                for nb in allowed_notebooks
            ))
            if is_allowed_notebook or row["title"] in whitelist_notes:
                kept.append(row)
        followed: Dict[str, List[str]] = {}
        if self.ids is not None:  # every note in one pass, so an item moved between notes keeps its id
            try:
                followed = self.ids.follow([{"id": r["id"], "body": r["body"] or ""} for r in kept])
            except Exception as e:  # the ids must never stop the lists being read
                logger.warning("Couldn't follow item ids: %s", e)

        for row in kept:
            note_id = row["id"]
            full_path = row["full_path"]
            title = row["title"]
            body = row["body"] or ""
            is_todo = bool(row["is_todo"])
            todo_completed = row["todo_completed"]

            # 1. Checklist items, with their heading, nesting and someday context
            note_tasks = checklist_tasks(note_id, title, full_path, body, self.joplin_cfg.someday_sections,
                                         ids=followed.get(note_id))
            tasks.extend(note_tasks)
            found_checkboxes = bool(note_tasks) or any(DONE_CHECKBOX_REGEX.match(l) for l in body.splitlines())

            # 2. If it is an uncompleted todo note without internal checkboxes, treat the note itself as a task
            if is_todo and not found_checkboxes and todo_completed == 0:
                tasks.append(
                    TaskItem(
                        id=note_id,
                        source_notebook=full_path,
                        title=title,
                        description=body.strip(),
                        is_checkbox_item=False,
                        parent_note_title=None,
                        parent_note_id=None,
                    )
                )

        return tasks

    def list_notebooks(self, db_path: Optional[Path] = None) -> List[str]:
        """Top-level notebook names, for choosing which ones to read."""
        path = db_path or self.config.resolve_joplin_db_path()
        if not path or not path.is_file():
            return []
        try:
            with self._open_db(path) as conn:
                rows = conn.execute("SELECT title FROM folders WHERE deleted_time = 0 AND (parent_id = '' OR parent_id IS NULL) "
                                    "ORDER BY title").fetchall()
        except sqlite3.Error as e:
            logger.warning("Couldn't list Joplin notebooks: %s", e)
            return []
        return [r["title"] for r in rows]

    def fetch_active_notes(self, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
        """Fetch all active non-archive notes with notebook path, title, body, and metadata."""
        path = db_path or self.config.resolve_joplin_db_path()
        if not path or not path.is_file():
            return []

        try:
            with self._open_db(path) as conn:
                cursor = conn.cursor()
                cursor.execute(JOPLIN_EXTRACTION_QUERY)
                rows = cursor.fetchall()
        except sqlite3.Error as e:
            logger.error("Failed reading Joplin SQLite: %s", e)
            return []

        allowed_notebooks = self.joplin_cfg.allowed_notebooks
        whitelist_notes = self.joplin_cfg.whitelist_notes
        notes: List[Dict[str, Any]] = []
        tags, changed = self._note_tags(path), self._note_changes(path)

        for row in rows:
            full_path = row["full_path"]
            title = row["title"]
            body = row["body"] or ""
            is_todo = bool(row["is_todo"])
            todo_completed = row["todo_completed"]

            excluded = any(full_path == nb or full_path.startswith(f"{nb} >") for nb in self.joplin_cfg.excluded_notebooks)
            is_allowed = not excluded and (not allowed_notebooks or any(
                full_path == nb or full_path.startswith(f"{nb} >")
                for nb in allowed_notebooks
            ))
            is_whitelisted = title in whitelist_notes

            if not (is_allowed or is_whitelisted):
                continue

            notes.append({
                "id": row["id"],
                "source_notebook": full_path,
                "title": title,
                "body": body,
                "is_todo": is_todo,
                "todo_completed": todo_completed,
                "tags": tags.get(row["id"], []),
                "updated_time": changed.get(row["id"], 0),
            })

        return notes

    def _note_changes(self, path: Path) -> Dict[str, int]:
        """When each note last changed, in Joplin's milliseconds."""
        try:
            with self._open_db(path) as conn:
                return {r[0]: int(r[1] or 0) for r in conn.execute("SELECT id, updated_time FROM notes")}
        except sqlite3.Error:  # a test database without them
            return {}

    def _note_tags(self, path: Path) -> Dict[str, List[str]]:
        """Each note's Joplin tags (a note tagged "private" never has its body sent to a cloud model)."""
        out: Dict[str, List[str]] = {}
        try:
            with self._open_db(path) as conn:
                for row in conn.execute("SELECT nt.note_id, t.title FROM note_tags nt JOIN tags t ON t.id = nt.tag_id"):
                    out.setdefault(row[0], []).append(row[1])
        except sqlite3.Error:  # an older profile, or a test database without tags
            pass
        return out

    def complete_task(self, task: TaskItem) -> Tuple[bool, str]:
        """Mark a task complete in Joplin.
        
        For checkboxes: Read-Modify-Write pattern on live note body via API.
        For todo notes: Sets todo_completed via API.
        """
        if not (self.joplin_cfg.api_token or self.joplin_cfg.peer_enabled):  # the desktop app, or the sync peer
            return False, "Joplin API token is not configured in config.toml"

        if task.is_checkbox_item:
            parent_id = task.parent_note_id
            if not parent_id:
                return False, f"Missing parent note ID for checkbox task {task.id}"

            # 1. Grab live note body
            live_note = self.api_client.get_note(parent_id, fields="id,title,body,updated_time")
            if not live_note or "body" not in live_note:
                return False, f"Could not retrieve note {parent_id} from Joplin Local API"

            body = live_note["body"]

            # 2. Targeted regex string replacement with conflict fallback
            target_pattern = re.compile(
                r"^([ \t]*)-\s*\[ \]\s*" + re.escape(task.title) + r"[ \t]*$",
                flags=re.MULTILINE,
            )

            if not target_pattern.search(body):
                logger.warning(
                    "Task '%s' was not found in note '%s'. Note may have been modified externally.",
                    task.title,
                    parent_id,
                )
                return False, f"Conflict: Task '{task.title}' was modified externally in Joplin"

            # 3. Replace only the single matching task checkbox
            # Keep the item's indentation so nested checklists stay nested
            updated_body = target_pattern.sub(lambda m: f"{m.group(1)}- [x] {task.title}", body, count=1)

            # 4. PUT updated body
            success = self.api_client.update_note(parent_id, {"body": updated_body})
            if success:
                return True, f"Checkbox task '{task.title}' marked complete"
            return False, "Failed to update note body via Joplin Local API"

        else:
            # Standard todo note completion
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            success = self.api_client.update_note(task.id, {"todo_completed": now_ms})
            if success:
                return True, f"Todo note '{task.title}' marked complete"
            return False, "Failed to complete todo note via Joplin Local API"

    def get_sync_note_body(self, notebook_name: str, subfolder_name: str, note_title: str) -> Optional[Dict[str, Any]]:
        """Fetch sync note body from Joplin, checking API first, then local SQLite DB fallback."""
        # 1. API search
        if self.joplin_cfg.api_token or self.joplin_cfg.peer_enabled:
            results = self.api_client.search_notes(note_title)
            for item in results:
                if item.get("title") == note_title:
                    note = self.api_client.get_note(item["id"])
                    if note:
                        return note

        # 2. Local SQLite DB fallback (mode=ro)
        path = self.config.resolve_joplin_db_path()
        if path and path.is_file():
            try:
                with self._open_db(path) as conn:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT n.id, n.title, n.body, n.updated_time, f.title as folder_title
                        FROM notes n
                        JOIN folders f ON n.parent_id = f.id
                        WHERE n.title = ? AND n.deleted_time = 0
                        LIMIT 1
                    """, (note_title,))
                    row = cur.fetchone()
                    if row:
                        return {
                            "id": row["id"],
                            "title": row["title"],
                            "body": row["body"] or "",
                            "updated_time": row["updated_time"],
                        }
            except sqlite3.Error as e:
                logger.warning("Failed reading sync note from local SQLite: %s", e)

        return None

    def upsert_sync_note(
        self,
        notebook_name: str,
        subfolder_name: str,
        note_title: str,
        note_body: str,
    ) -> Tuple[bool, str]:
        """Create or update the sync note via Joplin Local API."""
        if not (self.joplin_cfg.api_token or self.joplin_cfg.peer_enabled):  # the desktop app, or the sync peer
            return False, "Joplin API token is not configured in config.toml"

        if not self.api_client.ping():
            return False, "Joplin Local API is not reachable (is Joplin desktop running?)"

        # 1. Look up folders
        folders = self.api_client.get_folders()
        archive_folder = next((f for f in folders if f.get("title") == notebook_name), None)
        archive_id = archive_folder["id"] if archive_folder else None

        subfolder = next(
            (f for f in folders if f.get("title") == subfolder_name and (archive_id is None or f.get("parent_id") == archive_id)),
            None
        )
        if not subfolder:
            created_sub = self.api_client.create_folder(title=subfolder_name, parent_id=archive_id)
            if not created_sub or "id" not in created_sub:
                return False, f"Failed to create subfolder '{subfolder_name}' via Joplin API"
            subfolder_id = created_sub["id"]
        else:
            subfolder_id = subfolder["id"]

        # 2. Check if note already exists
        existing_notes = self.api_client.search_notes(note_title)
        matching_note = next(
            (n for n in existing_notes if n.get("title") == note_title and (n.get("parent_id") == subfolder_id or not n.get("parent_id"))),
            None
        )

        if matching_note:
            note_id = matching_note["id"]
            ok = self.api_client.update_note(note_id, {"body": note_body})
            if ok:
                return True, f"Updated sync note '{note_title}' (id: {note_id})"
            return False, f"Failed updating sync note '{note_title}'"
        else:
            created_note = self.api_client.create_note(title=note_title, body=note_body, parent_id=subfolder_id)
            if created_note and "id" in created_note:
                return True, f"Created sync note '{note_title}' (id: {created_note['id']})"
            return False, f"Failed creating sync note '{note_title}'"

