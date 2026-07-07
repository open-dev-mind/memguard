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
from typing import Callable, Optional

from memguard.config import load_config
from memguard.db import blob_to_vec, cosine, vec_to_blob
from memguard.embed import EmbedError, embed_texts
from memguard.tokens import count_tokens

MEMORY_TYPES = ["architecture", "bugfix", "convention", "decision", "pattern", "preference"]
_RRF_K = 60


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
) -> tuple[int, bool]:
    """Insert a memory; embedding is best-effort. Returns (rowid, embedded)."""
    if not content or not content.strip():
        raise ValueError("empty memory content")
    cfg = cfg or load_config()
    vec = None
    if embed:
        try:
            vecs = embed_texts([content], input_type="passage", cfg=cfg)
            vec = vecs[0] if vecs else None
        except EmbedError as exc:
            if warn:
                warn(f"embedding skipped ({exc}); stored without vector")
    cur = conn.execute(
        "INSERT INTO memories (type, content, project, tags, embedding) VALUES (?, ?, ?, ?, ?)",
        (mtype, content.strip(), project, _tags_to_json(tags),
         vec_to_blob(vec) if vec else None),
    )
    conn.commit()
    return int(cur.lastrowid), vec is not None


# --------------------------------------------------------------------------- #
# search
# --------------------------------------------------------------------------- #

def _fts_rows(conn, query, *, limit, project, mtype, match_any=False) -> list[sqlite3.Row]:
    match = _fts_query(query, match_any=match_any)
    if match is None:
        return []
    sql = ["SELECT m.* FROM memories_fts JOIN memories m ON m.id = memories_fts.rowid",
           "WHERE memories_fts MATCH ?"]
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


def _vec_rows(conn, qvec, *, limit, project, mtype) -> list[sqlite3.Row]:
    sql = "SELECT * FROM memories WHERE embedding IS NOT NULL"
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
    return [row for row, _score in scored[:limit]]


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
        rows = search(conn, query, mode="hybrid", limit=25, project=project,
                      cfg=cfg, touch_hits=True)
    else:
        sql = "SELECT * FROM memories"
        params: list[object] = []
        if project:
            sql += " WHERE project = ?"
            params.append(project)
        sql += " ORDER BY access_count DESC, created_at DESC LIMIT 50"
        rows = conn.execute(sql, params).fetchall()

    lines = [header]
    used = count_tokens(header)
    for r in rows:
        line = f"- [{r['type']}] {_one_line(r['content'])}"
        t = count_tokens(line)
        if used + t > budget:
            break
        lines.append(line)
        used += t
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
        vecs = embed_texts([r["content"] for r in chunk], input_type="passage", cfg=cfg)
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
