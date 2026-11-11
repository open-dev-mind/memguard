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
# Opt-out marker (`.memguard/standalone`, untracked): suppresses the linked-
# worktree redirect for a deliberately separate per-worktree store.
STANDALONE_MARKER = "standalone"
_BUSY_TIMEOUT_MS = 5000
_WORKTREE_MAX_HOPS = 8


class WorktreeError(FileNotFoundError):
    """Root resolution hit a broken or unresolvable git-worktree layout.

    Subclasses FileNotFoundError so every existing "no usable .memguard"
    handler (MCP tool errors, fail-open hooks) degrades the same way instead
    of crashing — the message, not the type, carries the diagnosis.
    """

_SCHEMA_HEAD = """\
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
    anchor       TEXT,
    -- WP8: the affirmative goal this memory answers ("how to mock the
    -- filesystem in CI"). It is a second, separately weighted search surface,
    -- and the only thing that makes negative knowledge findable: a `failure`
    -- says "don't", but the query that has to reach it says "how do I".
    intent       TEXT,
    -- Set when the memory was saved in a session that had read external
    -- content: the tool that brought it in. NULL = clean or cleared by a human.
    tainted      TEXT
);
"""

# Indexed columns and the triggers that feed them. Kept apart from _SCHEMA
# because the FTS migration has to drop and re-create exactly these — an
# external-content FTS table cannot grow a column in place.
_FTS_SCHEMA = """\
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, intent, content='memories', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, intent)
    VALUES (new.id, new.content, new.intent);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, intent)
    VALUES ('delete', old.id, old.content, old.intent);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content, intent ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, intent)
    VALUES ('delete', old.id, old.content, old.intent);
    INSERT INTO memories_fts(rowid, content, intent)
    VALUES (new.id, new.content, new.intent);
END;
"""

# Kept apart from _SCHEMA for the same reason as _FTS_SCHEMA: the channel
# migration has to re-create exactly this table, because `channel` sits in the
# primary key and SQLite cannot ALTER one in place.
_ROI_SCHEMA = """\
-- WP6 ROI loop: per-session outcome of every recall injection, mined offline
-- from Claude Code transcripts (roi.py). used: 0 = never consumed, 1 = content
-- overlap in assistant text, 2 = explicit fetch by id. Aggregates over this
-- table demote memories that keep getting injected but never used.
-- channel: which retrieval path delivered it ('recall' = prompt/session-start,
-- 'anchor' = post-edit). It is part of the key, not a plain column, because
-- the two channels cost tokens independently and a memory can arrive through
-- both in one session; 'unknown' marks rows mined before the split existed.
CREATE TABLE IF NOT EXISTS recall_roi (
    session_id   TEXT NOT NULL,
    scope        TEXT NOT NULL DEFAULT 'project',
    memory_id    INTEGER NOT NULL,
    channel      TEXT NOT NULL DEFAULT 'recall',
    injected     INTEGER NOT NULL DEFAULT 1,
    used         INTEGER NOT NULL DEFAULT 0,
    tokens       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, scope, memory_id, channel)
);

"""

_SCHEMA = _SCHEMA_HEAD + _FTS_SCHEMA + """\
-- WP8: overflow vectors. The embedding model caps its input, so a memory
-- longer than that cap used to have an invisible tail: stored, full-text
-- searchable, but absent from every vector search. Chunk 0 stays in
-- memories.embedding (the head carries the subject, and dedup compares
-- heads); chunks 1..n live here and a memory scores as the best of them.
CREATE TABLE IF NOT EXISTS memory_chunks (
    memory_id    INTEGER NOT NULL,
    ix           INTEGER NOT NULL,
    embedding    BLOB NOT NULL,
    PRIMARY KEY (memory_id, ix)
);

CREATE TRIGGER IF NOT EXISTS memories_chunks_ad AFTER DELETE ON memories BEGIN
    DELETE FROM memory_chunks WHERE memory_id = old.id;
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

""" + _ROI_SCHEMA + """\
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

-- Sessions that read external content (web, foreign MCP servers); a memory
-- saved later in one of them is labelled with `source` (hygiene.py).
CREATE TABLE IF NOT EXISTS tainted_sessions (
    session_id   TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- WP7/K1: per-client watermark for delta SessionStart injection. The first
-- session for a given client (Claude Code, Cline, Kimi...) still gets the
-- full micro-index + worklog; every later one only gets what changed since -
-- new memories and a worklog whose rendered text actually differs.
CREATE TABLE IF NOT EXISTS session_watermark (
    client            TEXT PRIMARY KEY,
    last_memory_id    INTEGER,     -- NULL means "never sent" - treat as 0
    worklog_hash      TEXT,
    updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Consult #58 backlog item 2: silent proof-of-life for the CLI-hook layer.
-- `claude hooks` (doctor) only proves the config FILE is correct; this proves
-- the live CLI actually calls the hook. Written once per (event, client) per
-- low-frequency event only (session-start/user-prompt-submit/stop/pre-compact
-- always touch the DB anyway) — pre-tool-use/post-tool-use are deliberately
-- excluded, they fire on every guarded tool call and doctor already gates
-- their latency; adding a write there on every allowed call would tax
-- exactly the metric that gate protects.
CREATE TABLE IF NOT EXISTS hook_heartbeat (
    event         TEXT NOT NULL,
    client        TEXT NOT NULL DEFAULT '',
    last_seen_at  TEXT NOT NULL DEFAULT (datetime('now')),
    version       TEXT NOT NULL DEFAULT '',
    count         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (event, client)
);

-- WP7/D1: content-hash embedding cache. Keyed by (hash, model) so switching
-- embedding models naturally invalidates it (different vector space) instead
-- of needing an explicit purge. Saves the NIM call/latency for content that
-- was already embedded verbatim before (retried writes, capture candidates
-- that duplicate an existing memory, reembed runs touching repeated text) -
-- context tokens are unaffected, this is pure API-call/latency hygiene.
CREATE TABLE IF NOT EXISTS embedding_cache (
    hash        TEXT NOT NULL,
    model       TEXT NOT NULL,
    embedding   BLOB NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (hash, model)
);

-- Evidence trail: every guarded tool call, not just the blocked ones.
-- rule_events answers "which rules earn their keep"; it is silent about what
-- an agent was allowed to do, so today a session that broke nothing leaves no
-- record at all. The hook_heartbeat comment above rejects a write on this path
-- as a latency tax — measured 2026-08-07 on this repo, the tax is 12 ms median
-- against a 466 ms hook call and a 750 ms doctor gate, i.e. ~2.5%. Unlike the
-- heartbeat (redundant proof-of-life, inferable from rule_events), the record
-- of allowed actions exists nowhere else, so it buys what it costs.
-- `target` is truncated by evidence.detail_chars and can still contain
-- whatever the agent typed - treat this table as sensitive as the shell it logs.
CREATE TABLE IF NOT EXISTS action_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tool         TEXT NOT NULL,
    decision     TEXT NOT NULL,            -- allow|block
    rule_id      TEXT,                     -- set when a rule blocked the call
    target       TEXT,                     -- file path / truncated command
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_action_log_created ON action_log (created_at);

-- `memguard contrast`: did a recalled memory change a model's answer to the
-- prompt it was recalled for? Keyed by a hash of the prompt, never its text:
-- transcripts hold whatever the user typed, and this table only needs to know
-- a sample was already judged.
CREATE TABLE IF NOT EXISTS contrast_results (
    session_id   TEXT NOT NULL,
    prompt_hash  TEXT NOT NULL,
    scope        TEXT NOT NULL DEFAULT 'project',
    memory_id    INTEGER NOT NULL,
    a_score      INTEGER NOT NULL,          -- applies-score without the memory
    b_score      INTEGER NOT NULL,          -- applies-score with it
    verdict      TEXT NOT NULL,             -- changed|redundant|no_effect
    generator    TEXT,
    judge        TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (session_id, prompt_hash, scope, memory_id)
);
"""


def _parse_gitfile(path: Path) -> Optional[Path]:
    """The path a `.git` FILE points at, or None when it is not a gitdir link.

    Bytes + surrogateescape and an explicit \\r strip: the file may have been
    touched by Notepad, and the path after `gitdir: ` is verbatim — spaces
    are legal and unquoted.
    """
    try:
        text = path.read_bytes().decode("utf-8", "surrogateescape")
    except OSError:
        return None
    line = text.strip()
    if not line.startswith("gitdir:"):
        return None
    return Path(line[len("gitdir:"):].strip())


def _core_worktree(config_path: Path) -> Optional[Path]:
    """`core.worktree` from a git config, or None. Relative to the git dir."""
    section = None
    try:
        lines = config_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip().lower()
        elif section == "core" and "=" in stripped:
            key, _, val = stripped.partition("=")
            if key.strip().lower() == "worktree":
                return Path(val.strip())
    return None


def resolve_worktree(candidate: Path) -> Path:
    """Map a linked-worktree checkout to its main working tree root.

    Returns *candidate* unchanged for regular checkouts (`.git` is a dir),
    non-repos, submodules and `--separate-git-dir` layouts (`.git` file but
    no `commondir`), and roots opted out via `.memguard/standalone`. Only a
    candidate whose OWN `.git` entry is a worktree link is redirected —
    a `.memguard/` nested below the repo root is left alone.

    Raises WorktreeError for broken layouts (dangling gitdir, bare repo with
    no main checkout) — never falls back to a store that `git worktree
    remove` would silently destroy.
    """
    root = candidate
    for _ in range(_WORKTREE_MAX_HOPS):
        if (root / DIR_NAME / STANDALONE_MARKER).exists():
            return root
        gitfile = root / ".git"
        if not gitfile.is_file():
            return root
        gitdir = _parse_gitfile(gitfile)
        if gitdir is None:
            return root
        if not gitdir.is_absolute():
            gitdir = gitfile.parent / gitdir
        gitdir = Path(os.path.realpath(gitdir))
        if not gitdir.is_dir():
            raise WorktreeError(
                f"{root} looks like a git worktree but its gitdir {gitdir} is "
                "gone — run `git worktree repair` (or remove the stale checkout)")
        commondir_file = gitdir / "commondir"
        if not commondir_file.exists():
            return root
        try:
            rel = commondir_file.read_text(encoding="utf-8",
                                           errors="replace").strip()
        except OSError as exc:
            raise WorktreeError(f"unreadable {commondir_file}: {exc}") from exc
        common = Path(os.path.realpath(gitdir / rel))
        if not ((common / "HEAD").exists() and (common / "config").exists()):
            raise WorktreeError(
                f"{root} resolves to {common}, which does not look like a git "
                "dir — run `git worktree repair`")
        if common.name == ".git":
            new_root = common.parent
        else:
            wt = _core_worktree(common / "config")
            if wt is None:
                raise WorktreeError(
                    f"{root} belongs to a bare repository with no main checkout "
                    f"— set MEMGUARD_ROOT to the directory holding {DIR_NAME}/, "
                    f"or create {DIR_NAME}/{STANDALONE_MARKER} here")
            new_root = Path(os.path.realpath(common / wt))
        if new_root == root:
            return root
        root = new_root
    raise WorktreeError(
        f"gave up resolving worktree links after {_WORKTREE_MAX_HOPS} hops "
        f"from {candidate} — the gitdir chain loops or is hand-mangled")


def _redirect(candidate: Path) -> Path:
    """Worktree-aware final step of root resolution.

    A redirect is only taken when the main checkout actually has `.memguard/`
    — it is never created there implicitly. A worktree whose main checkout
    lacks it (e.g. the branch adding MemGuard) errors with guidance instead
    of planting a store that `git worktree remove` would destroy.
    """
    root = resolve_worktree(candidate)
    if root == candidate or (root / DIR_NAME).is_dir():
        return root
    raise WorktreeError(
        f"{candidate} is a git worktree of {root}, which has no {DIR_NAME}/ — "
        f"run `memguard init` there, or create "
        f"{DIR_NAME}/{STANDALONE_MARKER} in the worktree for a deliberately "
        "separate store")


def find_root(start: Optional[Path] = None, *, redirect: bool = True) -> Optional[Path]:
    """Nearest directory containing `.memguard/`, walking up from *start*.

    `MEMGUARD_ROOT` overrides (useful for hooks running outside the project).
    The user-scoped store (`~/.memguard`) is never a project root — without
    this, any directory under a home with a user store resolves to home.
    A root that is a linked git worktree resolves to its MAIN working tree
    (the worktree's own `.memguard/` has no DB — it is gitignored — and one
    created there would die with `git worktree remove`); `MEMGUARD_ROOT` goes
    through the same redirect, so pointing it at a worktree cannot reopen
    the silent-amnesia hole. `redirect=False` returns the raw candidate —
    diagnostics (doctor) use it to show both sides of the mapping.
    """
    env = os.environ.get("MEMGUARD_ROOT")
    if env:
        cand = Path(env).expanduser()
        return _redirect(cand) if redirect else cand
    start = (start or Path.cwd()).resolve()
    # both spellings of home: user_root() honors MEMGUARD_HOME / Path.home(),
    # expanduser tracks the login env even when Path.home() is redirected
    skip = {user_root(), Path(os.path.expanduser("~")) / DIR_NAME}
    for parent in [start, *start.parents]:
        if (parent / DIR_NAME) not in skip and (parent / DIR_NAME).is_dir():
            return _redirect(parent) if redirect else parent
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
    "intent": "TEXT",
    "tainted": "TEXT",
}


def _migrate_fts(conn: sqlite3.Connection) -> None:
    """Bring an older single-column FTS index up to (content, intent).

    fts5 has no ADD COLUMN and `CREATE VIRTUAL TABLE IF NOT EXISTS` silently
    keeps the old shape, so the index and its triggers are dropped and rebuilt
    from `memories` — cheap, because external-content FTS stores no copy of
    the text. Must run after the ALTER above, or the rebuild reads a table
    that has no `intent` yet.
    """
    if "intent" in {r["name"] for r in conn.execute("PRAGMA table_info(memories_fts)")}:
        return
    conn.executescript(
        "DROP TRIGGER IF EXISTS memories_ai;"
        "DROP TRIGGER IF EXISTS memories_ad;"
        "DROP TRIGGER IF EXISTS memories_au;"
        "DROP TABLE IF EXISTS memories_fts;"
        + _FTS_SCHEMA
        + "INSERT INTO memories_fts(memories_fts) VALUES('rebuild');")


def _migrate_recall_roi(conn: sqlite3.Connection) -> None:
    """Split ROI rows by retrieval channel on a DB that predates the column.

    `channel` belongs in the primary key, and SQLite cannot ALTER one, so the
    table is rebuilt. Existing rows are kept and labelled 'unknown' rather than
    assigned to a channel: they were mined when both channels landed in one
    row, so calling them 'recall' would invent a fact. `roi_scans` is cleared
    so the next scan re-mines the transcripts still on disk and replaces those
    rows with real per-channel ones; sessions older than the scan window keep
    the honest 'unknown'.
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(recall_roi)")}
    if not cols or "channel" in cols:
        return
    conn.executescript(
        "ALTER TABLE recall_roi RENAME TO recall_roi_old;"
        + _ROI_SCHEMA +
        "INSERT INTO recall_roi (session_id, scope, memory_id, channel, injected, used, tokens)"
        " SELECT session_id, scope, memory_id, 'unknown', injected, used, tokens"
        " FROM recall_roi_old;"
        "DROP TABLE recall_roi_old;"
        "DELETE FROM roi_scans;")


def _migrate(conn: sqlite3.Connection) -> None:
    """Idempotent, additive migration: ALTER in any column an old DB is missing."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(memories)")}
    for name, decl in _MEMORIES_ADDED_COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {decl}")
    _migrate_fts(conn)
    _migrate_recall_roi(conn)
    # Doctor's latency probe (`input=b"{}"`) used to log `tool = '?'` on every run.
    conn.execute("DELETE FROM action_log WHERE tool = '?'")


def _guard_create(p: Path) -> None:
    """Refuse to create a project DB inside a linked worktree.

    Defense in depth behind find_root's redirect: explicit paths (MCP
    `project_dir`, direct `connect(path)`) skip find_root entirely, and a DB
    planted in a worktree is destroyed unnoticed by `git worktree remove`.
    Fresh clones are unaffected — their `.git` is a directory.
    """
    if p.parent.name != DIR_NAME:
        return  # not a project-store layout (tests, ad-hoc paths)
    root = p.parent.parent
    resolved = resolve_worktree(root)
    if resolved != root:
        raise WorktreeError(
            f"refusing to create {p}: {root} is a git worktree — the project "
            f"DB lives in {resolved / DIR_NAME}; use that root (or create "
            f"{DIR_NAME}/{STANDALONE_MARKER} in the worktree for a "
            "deliberately separate store)")


def connect(path: Optional[Path] = None, *, create: bool = True) -> sqlite3.Connection:
    """Open (and initialise) the memory DB with sane pragmas."""
    p = Path(path) if path is not None else db_path()
    if not p.exists():
        if not create:
            raise FileNotFoundError(f"no MemGuard DB at {p} (run `memguard init`?)")
        _guard_create(p)
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=_BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode = WAL")
    # NORMAL loses nothing WAL can't replay and cuts fsyncs — the panel-agreed
    # setting for several parallel worktree agents sharing this store.
    conn.execute("PRAGMA synchronous = NORMAL")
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
