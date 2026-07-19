"""SQLite storage: memories table + FTS5 index + vector helpers.

One file per project (`.memguard/memory.db`), found by walking up from cwd —
like `.git`. WAL mode so several CLIs (Claude Code, Antigravity, a terminal)
can share the same memory concurrently. Vector search is brute-force cosine
over float32 BLOBs: no SQLite extensions, works everywhere, fast enough for
thousands of memories.
"""

from __future__ import annotations

import array
import math
import os
import sqlite3
from pathlib import Path
from typing import Optional

DIR_NAME = ".memguard"
DB_NAME = "memory.db"
_BUSY_TIMEOUT_MS = 5000

_SCHEMA = """\
CREATE TABLE IF NOT EXISTS memories (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    type         TEXT NOT NULL DEFAULT 'decision',
    content      TEXT NOT NULL,
    project      TEXT,
    tags         TEXT,
    embedding    BLOB,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    accessed_at  TEXT,
    access_count INTEGER NOT NULL DEFAULT 0,
    -- WP3 lifecycle: provenance, superseding, code anchor
    source_tool  TEXT,
    session      TEXT,
    supersedes_id INTEGER,
    anchor       TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, content='memories', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
    INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
END;

-- WP2: work state that must survive /clear and cross tools. Handoff is a single
-- overwritable object per project; open_questions persist until closed by hand.
CREATE TABLE IF NOT EXISTS handoff (
    project      TEXT PRIMARY KEY,
    goal         TEXT,
    progress     TEXT,
    next_step    TEXT,
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS open_questions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    project      TEXT NOT NULL DEFAULT '',
    question     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'open',
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at    TEXT
);

-- WP6: what automatic recall already injected into a session. Injected blocks
-- stay in the conversation (resent with every later prompt), so re-injecting
-- the same memory in the same session is pure token waste — this table lets
-- the recall hook skip it. Lives in the project DB only; user-store hits are
-- keyed here too via the scope column.
CREATE TABLE IF NOT EXISTS recall_log (
    session_id   TEXT NOT NULL,
    scope        TEXT NOT NULL DEFAULT 'project',
    memory_id    INTEGER NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (session_id, scope, memory_id)
);

-- WP6 ROI loop: per-session outcome of every recall injection, mined offline
-- from Claude Code transcripts (roi.py). used: 0 = never consumed, 1 = content
-- overlap in assistant text, 2 = explicit fetch by id. Aggregates over this
-- table demote memories that keep getting injected but never used.
CREATE TABLE IF NOT EXISTS recall_roi (
    session_id   TEXT NOT NULL,
    scope        TEXT NOT NULL DEFAULT 'project',
    memory_id    INTEGER NOT NULL,
    injected     INTEGER NOT NULL DEFAULT 1,
    used         INTEGER NOT NULL DEFAULT 0,
    tokens       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, scope, memory_id)
);

-- Which transcript files were already mined, keyed by size so a grown file
-- (session continued) is rescanned and an unchanged one is skipped.
CREATE TABLE IF NOT EXISTS roi_scans (
    session_id   TEXT PRIMARY KEY,
    file_size    INTEGER NOT NULL DEFAULT 0,
    scanned_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- WP5: rule firings, so `memguard report` can show which rules actually earn
-- their keep. Written only when a rule fires (rare), not on every tool call.
CREATE TABLE IF NOT EXISTS rule_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id      TEXT NOT NULL,
    kind         TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Kimi Code's SessionStart hook cannot inject text, so the session-start
-- content rides the FIRST UserPromptSubmit of a session instead; this table
-- marks the sessions already greeted so it fires exactly once per session.
CREATE TABLE IF NOT EXISTS greeted_sessions (
    session_id   TEXT PRIMARY KEY,
    ts           REAL NOT NULL
);

-- Passive capture (WP: write side off the agent's politeness): decision-like
-- sentences mined from transcripts wait here for human review — nothing
-- enters memory without an explicit accept, and stale candidates expire.
CREATE TABLE IF NOT EXISTS capture_queue (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    content      TEXT NOT NULL,
    session_id   TEXT,
    transcript   TEXT,
    status       TEXT NOT NULL DEFAULT 'open',   -- open|accepted|rejected|expired
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    decided_at   TEXT
);
"""


def find_root(start: Optional[Path] = None) -> Optional[Path]:
    """Nearest directory containing `.memguard/`, walking up from *start*.

    `MEMGUARD_ROOT` overrides (useful for hooks running outside the project).
    The user-scoped store (`~/.memguard`) is never a project root — without
    this, any directory under a home with a user store resolves to home.
    """
    env = os.environ.get("MEMGUARD_ROOT")
    if env:
        return Path(env).expanduser()
    start = (start or Path.cwd()).resolve()
    # both spellings of home: user_root() honors MEMGUARD_HOME / Path.home(),
    # expanduser tracks the login env even when Path.home() is redirected
    skip = {user_root(), Path(os.path.expanduser("~")) / DIR_NAME}
    for parent in [start, *start.parents]:
        if (parent / DIR_NAME) not in skip and (parent / DIR_NAME).is_dir():
            return parent
    return None


def db_path(start: Optional[Path] = None) -> Path:
    """Project DB path: nearest `.memguard/` walking up, else `<start>/.memguard/`."""
    root = find_root(start)
    base = root if root is not None else (start or Path.cwd()).resolve()
    return base / DIR_NAME / DB_NAME


def user_root() -> Path:
    """The user-scoped store lives in `~/.memguard/` (shared across every
    project). `MEMGUARD_HOME` overrides the home dir (tests, non-standard setups)."""
    home = os.environ.get("MEMGUARD_HOME")
    base = Path(home).expanduser() if home else Path.home()
    return base / DIR_NAME


def user_db_path() -> Path:
    return user_root() / DB_NAME


# Columns added to `memories` after 0.1.0. CREATE TABLE IF NOT EXISTS never
# alters an existing table, so DBs created earlier need these backfilled.
_MEMORIES_ADDED_COLUMNS = {
    "source_tool": "TEXT",
    "session": "TEXT",
    "supersedes_id": "INTEGER",
    "anchor": "TEXT",
}


def _migrate(conn: sqlite3.Connection) -> None:
    """Idempotent, additive migration: ALTER in any column an old DB is missing."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(memories)")}
    for name, decl in _MEMORIES_ADDED_COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {decl}")


def connect(path: Optional[Path] = None, *, create: bool = True) -> sqlite3.Connection:
    """Open (and initialise) the memory DB with sane pragmas."""
    p = Path(path) if path is not None else db_path()
    if not p.exists():
        if not create:
            raise FileNotFoundError(f"no MemGuard DB at {p} (run `memguard init`?)")
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=_BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(_SCHEMA)
    _migrate(conn)
    conn.commit()
    return conn


# --- embedding (de)serialisation + similarity ---

def vec_to_blob(vec: list[float]) -> bytes:
    """Pack a float vector as little-endian float32 bytes."""
    return array.array("f", vec).tobytes()


def blob_to_vec(blob: bytes) -> list[float]:
    """Unpack float32 bytes back into a Python list."""
    a = array.array("f")
    a.frombytes(blob)
    return list(a)


def cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity in [-1, 1]; 0.0 for empty/mismatched/zero vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)
