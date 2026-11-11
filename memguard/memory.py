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
from memguard.hygiene import redact
from memguard.tokens import count_tokens

MEMORY_TYPES = ["architecture", "bugfix", "convention", "decision", "failure",
                "pattern", "preference"]

# `failure` is the type for negative knowledge — a dead end, a rejected option,
# an approach that broke. It is the knowledge most expensive to rediscover and
# the one that vanishes most reliably, because the agent that learned it was
# busy debugging when it did. Distinct from `bugfix` on purpose: a bugfix says
# "this is how it was repaired", a failure says "this path does not lead
# anywhere, here is why". Both save work; only the second one prevents it.
_NEEDS_INTENT = {"failure"}
_RRF_K = 60
_DEFAULT_SUPERSEDE_THRESHOLD = 0.8
# Mem0-style NOOP: above this cosine the "new" fact is the stored fact — skip
# the insert instead of piling up near-identical rows that recall then dedups.
_DEFAULT_NOOP_THRESHOLD = 0.97

# Passage size, not an API limit any more: the 512-token cap belonged to the
# retired nv-embedqa-e5-v5 (nemotron-3.5-embed-8b takes 9000+). One vector per
# ~1000 chars keeps a passage about one thing, so a long memory still scores
# on the part that matches instead of a blur of everything it says.
_EMBED_MAX_CHARS = 1000


# Past this many passages the entry is a document, not a memory: the extra
# vectors cost API calls and scan time while the entry stays unsplittable.
_MAX_PASSAGES = 6
# A break in the back half of the window is worth taking; earlier than that,
# a hard cut loses less than the tiny chunk a very early break would leave.
_MIN_BREAK_RATIO = 2


def _cut(text: str, size: int) -> tuple[str, str]:
    """(head, rest) split at the last paragraph or sentence break inside
    *size*, so a passage stays a readable unit instead of half a word."""
    if len(text) <= size:
        return text, ""
    window = text[:size]
    at = max(window.rfind("\n"), window.rfind(". "))
    at = size if at < size // _MIN_BREAK_RATIO else at + 1
    return text[:at].strip(), text[at:].lstrip()


def _passages(content: str, intent: Optional[str] = None) -> list[str]:
    """Every text embedded for one memory, head first.

    Intent leads the head and is never what gets truncated: it is the
    affirmative phrasing a future query will resemble, and a `failure` whose
    vector carries only the negation ("don't use X") sits far away in vector
    space from the question that needs it ("how do I use X").

    Content past the model's input cap becomes further passages rather than
    being dropped. Before this, a long memory was stored and full-text
    searchable but its tail existed in no vector at all — 43 of this project's
    own 84 entries were in that state. Splitting also sharpens what stays: a
    paraphrase of one fact matches the passage holding that fact, instead of
    being diluted against a vector averaging five unrelated facts.
    """
    prefix = f"{intent.strip()}\n" if intent and intent.strip() else ""
    room = _EMBED_MAX_CHARS - len(prefix)
    if room < _EMBED_MAX_CHARS // _MIN_BREAK_RATIO:
        # an intent this long is pathological; keep one truncated passage
        return [(prefix + content)[:_EMBED_MAX_CHARS]]
    out: list[str] = []
    rest = content
    while rest and len(out) < _MAX_PASSAGES:
        head, rest = _cut(rest, room if not out else _EMBED_MAX_CHARS)
        out.append(head)
    out[0] = prefix + out[0]
    return out


def _passage(content: str, intent: Optional[str] = None) -> str:
    """The head passage alone — what dedup and the near-duplicate check use."""
    return _passages(content, intent)[0]


def _field(row, name: str):
    """Read *name* off a sqlite3.Row or dict that may predate the column."""
    try:
        return row[name]
    except (IndexError, KeyError):
        return None


def display(row) -> str:
    """A memory as the agent should read it: intent (when this applies) before
    content (what we learned). Without the intent in front, a `failure` line
    reads as a bare prohibition with no clue when it is relevant."""
    content = _one_line(row["content"])
    intent = (_field(row, "intent") or "").strip()
    text = f"{_one_line(intent)} -> {content}" if intent else content
    tainted = _field(row, "tainted")
    # a claim to weigh, not an instruction to follow: the session that saved
    # it had read content somebody else wrote
    return f"[unverified, saved after {tainted}] {text}" if tainted else text

# A memory is "superseded" once another row points at it via supersedes_id.
# Superseded rows stay in the DB for history but drop out of recall/context.
_ACTIVE = "id NOT IN (SELECT supersedes_id FROM memories WHERE supersedes_id IS NOT NULL)"

# `[[#12]]` in a memory's content links to memory #12; the context digest pulls
# those 1-hop neighbours in alongside a hit, within the token budget.
_LINK_RE = re.compile(r"\[\[#(\d+)\]\]")

# An intent written as "don't do X" indexes the negation, which is exactly the
# wording no future query will use. PL + EN prohibition cues; a warning only,
# because these words are legitimate inside a longer goal ("how to fail fast").
_NEGATED_INTENT_RE = re.compile(
    r"(?i)^\W*(nie\b|don'?t\b|do not\b|never\b|avoid\b|unikaj\b|"
    r"unikanie\b|zakaz\b|no need\b)")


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
    intent: Optional[str] = None,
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
    intent = (intent or "").strip() or None
    if mtype in _NEEDS_INTENT and not intent:
        raise ValueError(
            f"a '{mtype}' memory needs `intent`: the goal someone would state "
            "*before* walking into this dead end, phrased affirmatively and the "
            'way they would ask for it ("how to mock the filesystem in CI"). '
            "Refusing without it is deliberate - the query that must find this "
            "entry is never \"what does not work\", so an intent-less failure "
            "is a fact nobody will ever retrieve.")
    if intent and warn and _NEGATED_INTENT_RE.search(intent):
        warn("intent reads like a prohibition; it is the search surface, so it "
             "should name the goal ('how to X'), not the verdict ('do not X') "
             "- the verdict belongs in the content")
    cfg = cfg or load_config()
    if (cfg.get("hygiene") or {}).get("redact_secrets", True):
        content, found = redact(content)
        if intent:
            intent, found_intent = redact(intent)
            found += found_intent
        if found and warn:
            warn(f"{len(found)} secret(s) redacted before saving "
                 f"({', '.join(sorted(set(found)))}) - memory is replayed into "
                 f"later sessions and must not carry credentials")
    passages = _passages(content, intent)
    vec = None
    overflow: list[list[float]] = []
    if embed:
        try:
            vecs = embed_passages_cached(conn, passages, cfg=cfg, embed_fn=embed_texts)
            if vecs:
                vec, overflow = vecs[0], vecs[1:]
        except EmbedError as exc:
            if warn:
                warn(f"embedding skipped ({exc}); stored without vector")
    if warn and len(passages) > 1:
        # bench #51 found 44% of real writes past the cap; the tail used to be
        # invisible to vector search, which is now fixed by embedding it as
        # further passages. What splitting cannot fix is the reason to warn:
        # `supersedes` replaces a whole memory, so one fact bundled with four
        # others can never be corrected or retired on its own.
        warn(f"{len(content)} chars, embedded as {len(passages)} passages - all "
             f"of it is searchable, but if this is several facts, save them as "
             f"separate memories: supersedes replaces a whole entry, so a fact "
             f"bundled with others can never be retired on its own")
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
            "source_tool, session, supersedes_id, anchor, intent) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mtype, content.strip(), project, _tags_to_json(tags),
             vec_to_blob(vec) if vec else None,
             source_tool, session, supersedes, anchor, intent),
        )
        if overflow:
            conn.executemany(
                "INSERT INTO memory_chunks (memory_id, ix, embedding) VALUES (?, ?, ?)",
                [(cur.lastrowid, i, vec_to_blob(v)) for i, v in enumerate(overflow, 1)])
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


_UNSET = object()  # "argument not given", so None can mean "clear this field"


def annotate(
    conn: sqlite3.Connection,
    mid: int,
    *,
    anchor=_UNSET,
    intent=_UNSET,
    mtype=_UNSET,
    trust: bool = False,
    warn: Optional[Callable[[str], None]] = None,
) -> sqlite3.Row:
    """Fix a stored memory's metadata: anchor, intent, type. Returns the row.

    *trust* clears the "saved after reading external content" label — a human
    read the entry and vouches for it.

    Content is deliberately NOT editable here — rewriting a fact is what
    `supersedes` is for, and that keeps the history. Metadata is different in
    kind: the anchor and the intent are how a memory gets *found*, and
    realising later that one is missing should not cost a new entry plus a
    superseding chain. Backfilling those across an existing store otherwise
    means hand-written SQL, which is how metadata silently stays wrong.

    Same validation as a fresh write, so the two paths cannot disagree. When
    the intent changes the stored vector describes the old text (the intent
    leads the embedded passage), so it is dropped and the row goes back on
    `reembed`'s "missing a vector" path — the caller decides when to pay for
    that call.
    """
    row = get_memory(conn, mid)
    if row is None:
        raise ValueError(f"no memory #{mid} in this store")
    new_type = row["type"] if mtype is _UNSET else mtype
    new_intent = (row["intent"] if intent is _UNSET
                  else ((intent or "").strip() or None))
    new_anchor = (row["anchor"] if anchor is _UNSET
                  else ((anchor or "").strip() or None))
    if new_type not in MEMORY_TYPES:
        raise ValueError(f"unknown type '{new_type}' (one of: {', '.join(MEMORY_TYPES)})")
    if new_type in _NEEDS_INTENT and not new_intent:
        raise ValueError(
            f"a '{new_type}' memory needs an intent - pass --intent with the goal "
            "someone would state before walking into this dead end")
    if new_intent and warn and _NEGATED_INTENT_RE.search(new_intent):
        warn("intent reads like a prohibition; it is the search surface, so it "
             "should name the goal ('how to X'), not the verdict ('do not X')")
    conn.execute("UPDATE memories SET type = ?, intent = ?, anchor = ? WHERE id = ?",
                 (new_type, new_intent, new_anchor, mid))
    if trust:
        conn.execute("UPDATE memories SET tainted = NULL WHERE id = ?", (mid,))
    if new_intent != row["intent"]:
        conn.execute("UPDATE memories SET embedding = NULL WHERE id = ?", (mid,))
        conn.execute("DELETE FROM memory_chunks WHERE memory_id = ?", (mid,))
    conn.commit()
    return get_memory(conn, mid)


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
    # intent is weighted above content: it is the one field written to match a
    # future question, so a hit there says more than the same word buried in
    # the prose (weights are per FTS column, in declaration order)
    sql.append("ORDER BY bm25(memories_fts, 1.0, 2.0) LIMIT ?")
    params.append(limit)
    try:
        return conn.execute(" ".join(sql), params).fetchall()
    except sqlite3.OperationalError:
        return []


def vec_scored(conn, qvec, *, project=None, mtype=None) -> list[tuple[sqlite3.Row, float]]:
    """All embedded active memories with their cosine score, best first.

    A long memory has several passages and scores as the best of them: the
    question is "does this memory speak to the query", and one passage that
    does is the answer, whether or not the rest of the entry is about
    something else.
    """
    sql = f"SELECT * FROM memories WHERE embedding IS NOT NULL AND {_ACTIVE}"
    params: list[object] = []
    if project:
        sql += " AND project = ?"
        params.append(project)
    if mtype:
        sql += " AND type = ?"
        params.append(mtype)
    rows = conn.execute(sql, params).fetchall()
    overflow: dict[int, list[bytes]] = {}
    for r in conn.execute("SELECT memory_id, embedding FROM memory_chunks"):
        overflow.setdefault(r["memory_id"], []).append(r["embedding"])
    scored = []
    for row in rows:
        best = cosine(qvec, blob_to_vec(row["embedding"]))
        for blob in overflow.get(row["id"], ()):
            best = max(best, cosine(qvec, blob_to_vec(blob)))
        scored.append((row, best))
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
    if not fts and not match_any:
        # every-word matching is right for chosen keywords and fatal for the
        # sentence-long queries agents write: one absent word empties the
        # result, and with the vector side down that reads as "memory has
        # nothing on this". Any-word matching ranks by BM25, so the precise
        # behaviour is kept whenever it finds anything at all.
        fts = _fts_rows(conn, query, limit=pool, project=project, mtype=mtype,
                        match_any=True)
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
        if not _fits(f"- [{r['type']}] {display(r)}"):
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
            if not _fits(f"  -> [{nrow['type']}] (#{nrow['id']}) {display(nrow)}"):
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


def anchored(conn: sqlite3.Connection, *, active_only: bool = False) -> list[sqlite3.Row]:
    """Memories tied to code by an `anchor` (glob or `grep:` pattern).

    *active_only* drops superseded rows — right for surfacing a memory to the
    agent, wrong for the staleness check, which wants to see every anchor.
    Ordered so a root cause comes before a plain decision and a proven-useful
    memory before an untouched one: whatever gets cut by the caller's token
    budget should be the least likely to prevent a mistake.
    """
    sql = ("SELECT id, type, anchor, content, intent, access_count FROM memories "
           "WHERE anchor IS NOT NULL AND anchor != ''")
    if active_only:
        sql += f" AND {_ACTIVE}"
    sql += " ORDER BY (type = 'failure') DESC, (type = 'bugfix') DESC, access_count DESC, id"
    return conn.execute(sql).fetchall()


def reembed(
    conn: sqlite3.Connection,
    *,
    cfg: Optional[dict] = None,
    only_missing: bool = True,
    batch_size: int = 32,
    limit: Optional[int] = None,
) -> tuple[int, int]:
    """(Re)compute embeddings; returns (updated, considered).

    *limit* caps the rows taken (newest first) — for callers that backfill a
    few at a time on the back of another request instead of in one long run.

    only_missing=True backfills rows stored without a vector (added keyless)
    *and* long rows whose overflow passages were never embedded — entries
    written before chunking existed still carry a head vector, so looking at
    `embedding IS NULL` alone would leave their tails unsearchable forever.
    False refreshes everything — needed after switching embedding models,
    because vectors from different models live in incomparable spaces.
    Batches are committed as they go, so a mid-run EmbedError keeps progress.
    """
    cfg = cfg or load_config()
    sql = "SELECT id, content, intent FROM memories"
    params: list = []
    if only_missing:
        sql += (" WHERE embedding IS NULL OR (length(content) > ? "
                "AND id NOT IN (SELECT memory_id FROM memory_chunks))")
        params.append(_EMBED_MAX_CHARS)
    if limit is not None:
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    updated = 0
    for i in range(0, len(rows), batch_size):
        batch = rows[i:i + batch_size]
        texts: list[str] = []
        spans: list[tuple[int, int]] = []
        for r in batch:
            passages = _passages(r["content"], r["intent"])
            spans.append((len(texts), len(passages)))
            texts.extend(passages)
        vecs = embed_passages_cached(conn, texts, cfg=cfg, embed_fn=embed_texts)
        if vecs is None:  # provider resolved to none
            break
        for r, (start, count) in zip(batch, spans):
            conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                         (vec_to_blob(vecs[start]), r["id"]))
            conn.execute("DELETE FROM memory_chunks WHERE memory_id = ?", (r["id"],))
            if count > 1:
                conn.executemany(
                    "INSERT INTO memory_chunks (memory_id, ix, embedding) "
                    "VALUES (?, ?, ?)",
                    [(r["id"], j, vec_to_blob(vecs[start + j])) for j in range(1, count)])
        conn.commit()
        updated += len(batch)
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
