"""Memory core: add / search (FTS + vector + hybrid RRF) / context / stats / gc.

Search modes:
  fts    — BM25 full-text (always available, offline, model-free)
  vector — cosine over stored embeddings (needs an embedding provider)
  hybrid — reciprocal-rank fusion of both (default; degrades to fts silently)
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Callable, Optional

from memguard.config import load_config
from memguard.db import blob_to_vec, cosine, vec_to_blob
from memguard.embed import EmbedError, embed_passages_cached, embed_texts
from memguard.tokens import count_tokens

MEMORY_TYPES = ["architecture", "bugfix", "convention", "decision", "pattern", "preference"]
_RRF_K = 60
_DEFAULT_SUPERSEDE_THRESHOLD = 0.9
# Mem0-style NOOP: above this cosine the "new" fact is the stored fact — skip
# the insert instead of piling up near-identical rows that recall then dedups.
_DEFAULT_NOOP_THRESHOLD = 0.97

# nv-embedqa-e5-v5 rejects inputs over 512 tokens (HTTP 400) — one long memory
# used to abort a whole reembed run and long memories could never get vectors
# at all. Polish + markdown runs ~2 chars/token, so 1000 chars stays safe, and a memory's head
# carries its subject, so the truncated vector still lands recall correctly.
_EMBED_MAX_CHARS = 1000


def _passage(content: str) -> str:
    return content[:_EMBED_MAX_CHARS]

# A memory is "superseded" once another row points at it via supersedes_id.
# Superseded rows stay in the DB for history but drop out of recall/context.
_ACTIVE = "id NOT IN (SELECT supersedes_id FROM memories WHERE supersedes_id IS NOT NULL)"

# `[[#12]]` in a memory's content links to memory #12; the context digest pulls
# those 1-hop neighbours in alongside a hit, within the token budget.
_LINK_RE = re.compile(r"\[\[#(\d+)\]\]")


def _link_ids(content: str) -> list[int]:
    seen: list[int] = []
    for m in _LINK_RE.findall(content or ""):
        i = int(m)
        if i not in seen:
            seen.append(i)
    return seen


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _fts_query(raw: str, *, match_any: bool = False) -> Optional[str]:
    """Safe FTS5 MATCH string: tokens quoted; AND by default, OR for recall.

    match_any is what makes natural-language prompts usable as queries: a
    question like "how does auth work?" should hit an "auth uses JWT" memory
    on the shared token, ranked by BM25 — requiring every word would miss it.
    Short tokens are dropped in that mode to keep stopwords from over-matching.
    """
    tokens = [t for t in re.split(r"\s+", (raw or "").strip()) if t]
    if match_any:
        tokens = [t for t in tokens if len(t) >= 3]
    if not tokens:
        return None
    quoted = ['"' + t.replace('"', '""') + '"' for t in tokens]
    return " OR ".join(quoted) if match_any else " ".join(quoted)


def _tags_to_json(tags: Optional[str]) -> Optional[str]:
    if not tags:
        return None
    items = [t.strip() for t in tags.split(",") if t.strip()]
    return json.dumps(items) if items else None


def _one_line(text: str) -> str:
    return " ".join(text.split())


def touch(conn: sqlite3.Connection, ids: list[int]) -> None:
    """Bump access stats for recalled rows (feeds gc + session-start ranking)."""
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    conn.execute(
        f"UPDATE memories SET access_count = access_count + 1, "
        f"accessed_at = datetime('now') WHERE id IN ({marks})",
        ids,
    )
    conn.commit()


# --------------------------------------------------------------------------- #
# add
# --------------------------------------------------------------------------- #

def add_memory(
    conn: sqlite3.Connection,
    content: str,
    mtype: str = "decision",
    *,
    project: Optional[str] = None,
    tags: Optional[str] = None,
    cfg: Optional[dict] = None,
    embed: bool = True,
    warn: Optional[Callable[[str], None]] = None,
    source_tool: Optional[str] = None,
    session: Optional[str] = None,
    supersedes: Optional[int] = None,
    anchor: Optional[str] = None,
    on_near: Optional[Callable[[sqlite3.Row, float], None]] = None,
    supersede_threshold: float = _DEFAULT_SUPERSEDE_THRESHOLD,
    on_noop: Optional[Callable[[sqlite3.Row, float], None]] = None,
    noop_threshold: float = _DEFAULT_NOOP_THRESHOLD,
) -> tuple[int, bool]:
    """Insert a memory; embedding is best-effort. Returns (rowid, embedded).

    Provenance (*source_tool*/*session*) and *anchor* are stored as given.
    *supersedes* records that this memory replaces #N (which then drops out of
    recall). When embeddings are on and no explicit *supersedes* is passed,
    near-duplicates are handled in two bands:

      * >= *noop_threshold* — the fact is already stored: skip the insert
        (NOOP) and return the existing row's id; *on_noop* is told about it.
        FTS-only adds (no vector) cannot be deduplicated this way.
      * >= *supersede_threshold* — similar but not identical: insert and
        report via *on_near*, which the caller turns into a "may supersede #N"
        hint. Superseding stays an explicit act.
    """
    if not content or not content.strip():
        raise ValueError("empty memory content")
    cfg = cfg or load_config()
    vec = None
    if embed:
        try:
            vecs = embed_passages_cached(conn, [_passage(content)], cfg=cfg,
                                         embed_fn=embed_texts)
            vec = vecs[0] if vecs else None
        except EmbedError as exc:
            if warn:
                warn(f"embedding skipped ({exc}); stored without vector")
        if vec is not None and warn and len(content) > _EMBED_MAX_CHARS:
            # bench #51: 44% of this project's real writes exceeded this quietly -
            # the tail becomes invisible to vector search with no signal to the
            # writer. Full text is still stored and stays FTS-searchable.
            warn(f"{len(content) - _EMBED_MAX_CHARS} char(s) past the "
                f"{_EMBED_MAX_CHARS}-char embedding limit won't be vector-searchable "
                f"(still full-text searchable) - consider splitting into separate facts")
    # worktree deferral (c) from memory #39: BEGIN IMMEDIATE closes a TOCTOU
    # race between the near-duplicate SELECT and the INSERT below. Deferred
    # (the sqlite3 default) lets a SELECT run and auto-commit with no lock
    # held, so two concurrent writers (two AI CLI sessions, or agents in
    # different worktrees sharing this store) can each see "no duplicate" and
    # both insert. IMMEDIATE takes the write lock before the SELECT, so a
    # second writer blocks until the first's whole check-then-insert commits
    # and then correctly sees it.
    conn.execute("BEGIN IMMEDIATE")
    try:
        if vec is not None and supersedes is None:
            near = _nearest_active(conn, vec, project=project)
            if near is not None:
                row, score = near
                if score >= noop_threshold:
                    if on_noop:
                        on_noop(row, score)
                    conn.commit()
                    return int(row["id"]), True
                if on_near is not None and score >= supersede_threshold:
                    on_near(row, score)
        cur = conn.execute(
            "INSERT INTO memories (type, content, project, tags, embedding, "
            "source_tool, session, supersedes_id, anchor) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mtype, content.strip(), project, _tags_to_json(tags),
             vec_to_blob(vec) if vec else None,
             source_tool, session, supersedes, anchor),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return int(cur.lastrowid), vec is not None


def _nearest_active(conn, qvec, *, project: Optional[str] = None,
                    exclude_id: Optional[int] = None) -> Optional[tuple[sqlite3.Row, float]]:
    """Most cosine-similar non-superseded memory to *qvec*, with its score."""
    sql = f"SELECT * FROM memories WHERE embedding IS NOT NULL AND {_ACTIVE}"
    params: list[object] = []
    if project:
        sql += " AND project = ?"
        params.append(project)
    if exclude_id is not None:
        sql += " AND id != ?"
        params.append(exclude_id)
    best: Optional[tuple[sqlite3.Row, float]] = None
    for row in conn.execute(sql, params).fetchall():
        score = cosine(qvec, blob_to_vec(row["embedding"]))
        if best is None or score > best[1]:
            best = (row, score)
    return best


def mark_supersedes(conn: sqlite3.Connection, new_id: int, old_id: int) -> None:
    """Record after the fact that memory #new_id supersedes #old_id."""
    conn.execute("UPDATE memories SET supersedes_id = ? WHERE id = ?", (old_id, new_id))
    conn.commit()


# --------------------------------------------------------------------------- #
# search
# --------------------------------------------------------------------------- #

def _fts_rows(conn, query, *, limit, project, mtype, match_any=False) -> list[sqlite3.Row]:
    match = _fts_query(query, match_any=match_any)
    if match is None:
        return []
    sql = ["SELECT m.* FROM memories_fts JOIN memories m ON m.id = memories_fts.rowid",
           "WHERE memories_fts MATCH ?",
           f"AND m.{_ACTIVE}"]
    params: list[object] = [match]
    if project:
        sql.append("AND m.project = ?")
        params.append(project)
    if mtype:
        sql.append("AND m.type = ?")
        params.append(mtype)
    sql.append("ORDER BY bm25(memories_fts) LIMIT ?")
    params.append(limit)
    try:
        return conn.execute(" ".join(sql), params).fetchall()
    except sqlite3.OperationalError:
        return []


def vec_scored(conn, qvec, *, project=None, mtype=None) -> list[tuple[sqlite3.Row, float]]:
    """All embedded active memories with their cosine score, best first."""
    sql = f"SELECT * FROM memories WHERE embedding IS NOT NULL AND {_ACTIVE}"
    params: list[object] = []
    if project:
        sql += " AND project = ?"
        params.append(project)
    if mtype:
        sql += " AND type = ?"
        params.append(mtype)
    scored = [(row, cosine(qvec, blob_to_vec(row["embedding"])))
              for row in conn.execute(sql, params).fetchall()]
    scored.sort(key=lambda rs: rs[1], reverse=True)
    return scored


def _vec_rows(conn, qvec, *, limit, project, mtype) -> list[sqlite3.Row]:
    return [row for row, _score in
            vec_scored(conn, qvec, project=project, mtype=mtype)[:limit]]


def _rrf(rankings: list[list[int]], k: int = _RRF_K) -> list[int]:
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, mid in enumerate(ranking):
            scores[mid] = scores.get(mid, 0.0) + 1.0 / (k + rank + 1)
    return sorted(scores, key=lambda m: scores[m], reverse=True)


def search(
    conn: sqlite3.Connection,
    query: str,
    *,
    mode: str = "hybrid",
    limit: int = 5,
    project: Optional[str] = None,
    mtype: Optional[str] = None,
    cfg: Optional[dict] = None,
    touch_hits: bool = True,
    match_any: bool = False,
) -> list[sqlite3.Row]:
    """Search memories. vector/hybrid degrade to fts when embeddings are absent.

    *match_any* switches FTS to OR semantics — use it when the query is a
    natural-language prompt rather than chosen keywords (automatic recall).
    """
    cfg = cfg or load_config()
    pool = max(limit * 4, 20)
    fts = _fts_rows(conn, query, limit=pool, project=project, mtype=mtype,
                    match_any=match_any)
    rows_by_id = {r["id"]: r for r in fts}
    order = [r["id"] for r in fts]

    if mode in ("vector", "hybrid"):
        qvec = None
        try:
            vecs = embed_texts([query], input_type="query", cfg=cfg)
            qvec = vecs[0] if vecs else None
        except EmbedError:
            qvec = None
        if qvec is not None:
            vec = _vec_rows(conn, qvec, limit=pool, project=project, mtype=mtype)
            for row in vec:
                rows_by_id.setdefault(row["id"], row)
            vec_order = [r["id"] for r in vec]
            order = vec_order if mode == "vector" else _rrf([order, vec_order])

    ids = order[:limit]
    if touch_hits:
        touch(conn, ids)
    return [rows_by_id[i] for i in ids]


# --------------------------------------------------------------------------- #
# single memory / per-session recall dedup
# --------------------------------------------------------------------------- #

def get_memory(conn: sqlite3.Connection, mid: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()


def superseded_by(conn: sqlite3.Connection, mid: int) -> Optional[int]:
    """Id of the memory that replaced #mid, or None if #mid is still active."""
    row = conn.execute(
        "SELECT id FROM memories WHERE supersedes_id = ?", (mid,)).fetchone()
    return int(row["id"]) if row else None


_RECALL_LOG_KEEP_DAYS = 14  # sessions never last this long; prune on write


def recalled(conn: sqlite3.Connection, session_id: str) -> set[tuple[str, int]]:
    """(scope, memory_id) pairs already injected into *session_id* by recall."""
    if not session_id:
        return set()
    return {(r["scope"], r["memory_id"]) for r in conn.execute(
        "SELECT scope, memory_id FROM recall_log WHERE session_id = ?", (session_id,))}


def log_recall(conn: sqlite3.Connection, session_id: str,
               items: list[tuple[str, int]]) -> None:
    """Record injected (scope, memory_id) pairs; prunes entries from old sessions."""
    if not session_id or not items:
        return
    conn.executemany(
        "INSERT OR IGNORE INTO recall_log (session_id, scope, memory_id) VALUES (?, ?, ?)",
        [(session_id, scope, mid) for scope, mid in items])
    conn.execute("DELETE FROM recall_log WHERE created_at < datetime('now', ?)",
                 (f"-{_RECALL_LOG_KEEP_DAYS} days",))
    conn.commit()


_GREETED_KEEP_SECONDS = 30 * 86400  # prune on write; sessions never last this long


def greeted(conn: sqlite3.Connection, session_id: str) -> bool:
    """True when *session_id* already got its first-prompt session greeting
    (Kimi path — SessionStart there cannot inject text)."""
    if not session_id:
        return False
    return conn.execute("SELECT 1 FROM greeted_sessions WHERE session_id = ?",
                        (session_id,)).fetchone() is not None


def mark_greeted(conn: sqlite3.Connection, session_id: str) -> None:
    """Record the greeting so it fires once per session; prunes old rows."""
    if not session_id:
        return
    conn.execute("INSERT OR IGNORE INTO greeted_sessions (session_id, ts) VALUES (?, ?)",
                 (session_id, time.time()))
    conn.execute("DELETE FROM greeted_sessions WHERE ts < ?",
                 (time.time() - _GREETED_KEEP_SECONDS,))
    conn.commit()


# --------------------------------------------------------------------------- #
# context / stats / gc
# --------------------------------------------------------------------------- #

def build_context(
    conn: sqlite3.Connection,
    *,
    budget: int = 1500,
    query: Optional[str] = None,
    project: Optional[str] = None,
    cfg: Optional[dict] = None,
    header: str = "# Project memory",
) -> str:
    """Token-budgeted context block; "" when there is nothing to say."""
    if query:
        # a context query is free-form ("how does auth work"), not hand-picked
        # keywords — AND semantics would demand every word matches and return
        # nothing (question #2); OR + BM25 ranking behaves like recall does
        rows = search(conn, query, mode="hybrid", limit=25, project=project,
                      cfg=cfg, touch_hits=True, match_any=True)
    else:
        sql = f"SELECT * FROM memories WHERE {_ACTIVE}"
        params: list[object] = []
        if project:
            sql += " AND project = ?"
            params.append(project)
        sql += " ORDER BY access_count DESC, created_at DESC LIMIT 50"
        rows = conn.execute(sql, params).fetchall()

    lines = [header]
    used = count_tokens(header)
    included: set[int] = set()

    def _fits(line: str) -> bool:
        nonlocal used
        t = count_tokens(line)
        if used + t > budget:
            return False
        lines.append(line)
        used += t
        return True

    for r in rows:
        if not _fits(f"- [{r['type']}] {_one_line(r['content'])}"):
            break
        included.add(r["id"])

    # 1-hop link expansion: pull the [[#N]] neighbours of what we included.
    for r in rows:
        if r["id"] not in included:
            continue
        for lid in _link_ids(r["content"]):
            if lid in included:
                continue
            nrow = conn.execute("SELECT * FROM memories WHERE id = ?", (lid,)).fetchone()
            if nrow is None:
                continue
            if not _fits(f"  -> [{nrow['type']}] (#{nrow['id']}) {_one_line(nrow['content'])}"):
                return "\n".join(lines) if len(lines) > 1 else ""
            included.add(lid)
    return "\n".join(lines) if len(lines) > 1 else ""


def stats(conn: sqlite3.Connection) -> dict:
    total = conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"]
    embedded = conn.execute(
        "SELECT COUNT(*) AS n FROM memories WHERE embedding IS NOT NULL").fetchone()["n"]
    by_type = {
        r["type"]: r["n"]
        for r in conn.execute(
            "SELECT type, COUNT(*) AS n FROM memories GROUP BY type ORDER BY n DESC")
    }
    return {"total": total, "embedded": embedded, "by_type": by_type}


def anchored(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Memories tied to code by an `anchor` (glob or `grep:` pattern)."""
    return conn.execute(
        "SELECT id, anchor, content FROM memories "
        "WHERE anchor IS NOT NULL AND anchor != ''").fetchall()


def reembed(
    conn: sqlite3.Connection,
    *,
    cfg: Optional[dict] = None,
    only_missing: bool = True,
    batch_size: int = 32,
) -> tuple[int, int]:
    """(Re)compute embeddings; returns (updated, considered).

    only_missing=True backfills rows stored without a vector (added keyless);
    False refreshes everything — needed after switching embedding models,
    because vectors from different models live in incomparable spaces.
    Batches are committed as they go, so a mid-run EmbedError keeps progress.
    """
    cfg = cfg or load_config()
    sql = "SELECT id, content FROM memories"
    if only_missing:
        sql += " WHERE embedding IS NULL"
    rows = conn.execute(sql).fetchall()
    updated = 0
    for i in range(0, len(rows), batch_size):
        chunk = rows[i:i + batch_size]
        vecs = embed_passages_cached(conn, [_passage(r["content"]) for r in chunk], cfg=cfg,
                                     embed_fn=embed_texts)
        if vecs is None:  # provider resolved to none
            break
        conn.executemany(
            "UPDATE memories SET embedding = ? WHERE id = ?",
            [(vec_to_blob(v), r["id"]) for r, v in zip(chunk, vecs)],
        )
        conn.commit()
        updated += len(chunk)
    return updated, len(rows)


def gc_candidates(conn: sqlite3.Connection, older_days: int) -> list[sqlite3.Row]:
    """Old, never/rarely-recalled memories (preview; deletion is explicit)."""
    return conn.execute(
        "SELECT * FROM memories WHERE created_at < datetime('now', ?) "
        "AND (accessed_at IS NULL OR accessed_at < datetime('now', ?)) "
        "AND access_count <= 1 ORDER BY created_at",
        (f"-{older_days} days", f"-{older_days} days"),
    ).fetchall()


def gc_delete(conn: sqlite3.Connection, ids: list[int]) -> int:
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    cur = conn.execute(f"DELETE FROM memories WHERE id IN ({marks})", ids)
    conn.commit()
    return cur.rowcount
