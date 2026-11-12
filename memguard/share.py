"""Team memory through git: `.memguard/shared.jsonl`.

memory.db is per-machine and git-ignored; this file is the part that travels.
One memory per line, keyed by a hash of its text and sorted by that key, so
the file is the same bytes on every machine that holds the same memories.
That is what makes `merge=union` safe: two branches that each added memories
merge into the union of their lines with no conflict, and a line both sides
carry is carried once.

Superseding crosses machines by key, not by row id (ids are local): a line
names the key of the memory it replaced, and an importer holding that one
retires it.

The file is content other people wrote. It is reviewed the way code is — in
the pull request that changes it — and nothing here treats it as more trusted
than that.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Optional

from memguard import db, worklog
from memguard.hygiene import redact
from memguard.memory import MEMORY_TYPES

FILE_NAME = "shared.jsonl"
_GITATTRIBUTES_LINE = f"{db.DIR_NAME}/{FILE_NAME} merge=union"
# session_watermark row remembering which version of the file was imported
_WATERMARK = "share:import"


def shared_path(root: Path) -> Path:
    return root / db.DIR_NAME / FILE_NAME


def _key(mtype: str, intent: Optional[str], content: str) -> str:
    raw = "\0".join([mtype, (intent or "").strip(), content.strip()])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _shared_text(row) -> tuple[str, Optional[str]]:
    """(content, intent) as they leave the machine: redacted. The key is taken
    over this form, so it is the same before and after the trip."""
    content = redact(row["content"])[0].strip()
    intent = (redact(row["intent"])[0].strip() or None) if row["intent"] else None
    return content, intent


def _row_key(row) -> str:
    content, intent = _shared_text(row)
    return _key(row["type"], intent, content)


def export_lines(conn: sqlite3.Connection) -> list[str]:
    """Every memory, superseded ones included: the history is what lets
    another machine retire its copy of a replaced entry, and a file that only
    ever gains lines is the kind `merge=union` handles without surprises."""
    rows = conn.execute("SELECT * FROM memories ORDER BY id").fetchall()
    key_of = {r["id"]: _row_key(r) for r in rows}
    lines = {}
    for row in rows:  # two rows with the same text: the later one speaks for the key
        content, intent = _shared_text(row)
        try:
            tags = json.loads(row["tags"]) if row["tags"] else []
        except ValueError:
            tags = []
        key = key_of[row["id"]]
        old = key_of.get(row["supersedes_id"])
        lines[key] = json.dumps({
            "key": key, "type": row["type"], "content": content, "intent": intent,
            "tags": tags, "anchor": row["anchor"], "created_at": row["created_at"],
            "source_tool": row["source_tool"], "tainted": row["tainted"],
            "supersedes": old if old != key else None,
        }, ensure_ascii=False, sort_keys=True)
    return [lines[k] for k in sorted(lines)]


def _ensure_union_merge(root: Path) -> bool:
    """Without merge=union two branches that both added a memory conflict on
    every merge, and a conflict-marked file imports nothing."""
    path = root / ".gitattributes"
    existing = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    if _GITATTRIBUTES_LINE in existing:
        return False
    path.write_text("\n".join([*existing, _GITATTRIBUTES_LINE]) + "\n", encoding="utf-8")
    return True


def export_file(conn: sqlite3.Connection, root: Path) -> tuple[int, bool]:
    """Write the shared file; returns (memories written, .gitattributes touched)."""
    # the file is rewritten from this store, so whatever teammates put in it
    # has to be in the store first or their lines would be exported away
    import_file(conn, root)
    lines = export_lines(conn)
    text = "".join(line + "\n" for line in lines)
    shared_path(root).write_bytes(text.encode("utf-8"))
    touched = _ensure_union_merge(root)
    # what was just written came from this store: nothing in it to import
    worklog.set_watermark(conn, _WATERMARK, worklog_hash=_digest(text.encode("utf-8")))
    return len(lines), touched


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def _entries(text: str) -> list[dict]:
    """Parsed lines, one per key; anything unreadable is skipped rather than
    failing the import — a half-merged file should still deliver the rest."""
    seen: dict[str, dict] = {}
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        content = entry.get("content")
        if (entry.get("type") not in MEMORY_TYPES or not isinstance(content, str)
                or not content.strip()):
            continue
        # A hand-written line can hold anything; a field of the wrong type
        # would fail the INSERT and take the whole import down with it.
        for field in ("intent", "anchor", "source_tool", "created_at", "tainted",
                      "supersedes"):
            if not isinstance(entry.get(field), str):
                entry[field] = None
        if not isinstance(entry.get("tags"), list):
            entry["tags"] = []
        # Redacted on the way in as on the way out: local rows are keyed over
        # their redacted text, so a secret in the file would never match its
        # own stored copy and the line would be imported again every time.
        entry["content"] = redact(content)[0].strip()
        entry["intent"] = (redact(entry["intent"])[0].strip() or None) if entry["intent"] else None
        # recomputed, never read from the line: the key is a claim about the
        # text, and a hand-edited line would otherwise carry a stale one
        entry["key"] = _key(entry["type"], entry["intent"], entry["content"])
        seen.setdefault(entry["key"], entry)
    return list(seen.values())


def import_text(conn: sqlite3.Connection, text: str) -> tuple[int, int]:
    """Add the memories this store does not hold; returns (added, retired).

    A key already present locally is left alone even when the local row has
    since been superseded — otherwise a teammate's older export would bring a
    retired memory back to life. Imported rows carry no vector; `reembed` (or
    the next successful memory_add) fills them in.
    """
    local = {_row_key(r): r["id"] for r in conn.execute("SELECT * FROM memories")}
    pending = [e for e in _entries(text) if e["key"] not in local]
    incoming = {e["key"] for e in pending}
    held = set(local.values())  # rows here before this import
    added = retired = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        while pending:
            # an entry waits until the one it replaces is in the store; when
            # nothing can move (a link into a cycle), the rest goes in unlinked
            ready = [e for e in pending if e["supersedes"] not in incoming]
            for entry in list(ready or pending):
                pending.remove(entry)
                incoming.discard(entry["key"])
                retired += _insert(conn, entry, local, held)
                added += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return added, retired


def _insert(conn: sqlite3.Connection, entry: dict, local: dict[str, int],
            held: set[int]) -> bool:
    """Insert one entry; True when it retired a row this store held as active
    (a link between two arriving entries is history, not a change here)."""
    old_id = local.get(entry["supersedes"])
    retires = old_id in held and conn.execute(
        "SELECT 1 FROM memories WHERE supersedes_id = ?", (old_id,)).fetchone() is None
    tags = [t for t in entry.get("tags") or [] if isinstance(t, str)]
    cur = conn.execute(
        "INSERT INTO memories (type, content, intent, tags, anchor, source_tool, "
        "tainted, supersedes_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))",
        (entry["type"], entry["content"].strip(),
         (entry.get("intent") or "").strip() or None,
         json.dumps(tags) if tags else None, entry.get("anchor"),
         entry.get("source_tool"), entry.get("tainted"), old_id,
         entry.get("created_at")))
    local[entry["key"]] = cur.lastrowid
    return retires


def import_file(conn: sqlite3.Connection, root: Path, *,
                only_if_changed: bool = False) -> Optional[tuple[int, int]]:
    """Import the shared file. None when there is none, or when
    *only_if_changed* and this exact version was already imported."""
    path = shared_path(root)
    try:
        data = path.read_bytes()
    except OSError:
        return None
    digest = _digest(data)
    if only_if_changed:
        mark = worklog.get_watermark(conn, _WATERMARK)
        if mark is not None and mark["worklog_hash"] == digest:
            return None
    result = import_text(conn, data.decode("utf-8", errors="replace"))
    worklog.set_watermark(conn, _WATERMARK, worklog_hash=digest)
    return result
