"""Passive capture: mine decision-like sentences from transcripts for review.

The memory write path otherwise rides on the agent's politeness — a model
that never calls memory_add leaves the DB empty. This module extracts
candidate facts from Claude Code transcripts (the same files ROI mining
reads) into a review queue. Nothing reaches memory without an explicit
`memguard review --accept`; unreviewed candidates expire (default-reject).
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Optional

from memguard.config import load_config
from memguard.embed import EmbedError, embed_passages_cached, embed_texts
from memguard.memory import _nearest_active
from memguard.roi import transcript_dir

# A candidate must match one of these (EN + PL decision/convention/root-cause
# markers) and stay within sane sentence bounds — precision over recall: a
# noisy queue gets ignored, and an ignored queue is worse than none.
_MARKERS = re.compile(
    r"(?i)\b(?:"
    r"decided to|we (?:chose|will use|settled on)|root cause (?:was|is)|"
    r"the convention is|from now on|"
    r"zdecydowa\w+ (?:się )?(?:na|że)|wybra\w+ (?:bibliotek|podejści|architektur)\w*|"
    r"przyczyn\w+ (?:błędu|problemu )?(?:była|jest|było)|"
    r"(?:była|jest|było) przyczyn\w+|konwencj\w+ (?:jest|to)|"
    r"od teraz|ustali\w+, że|rekomenduję|rekomendacja:|decyzja[:\s]"
    r")\b")

_MIN_LEN, _MAX_LEN = 40, 400
_EXPIRE_DAYS = 14

# Embedding gate: a candidate this cosine-close to an active memory is a
# paraphrase of a saved fact, not news. Deliberately far below memory_add's
# NOOP band (0.97): the first live harvest showed 7/10 candidates were known
# facts reworded across languages — word Jaccard cannot see that, vectors can.
# Aggressive is right here: a wrongly dropped candidate costs one queue entry,
# a flooded queue costs the whole feature (it stops being read).
_KNOWN_VEC_THRESHOLD = 0.80

# Chatter about saves already made ("decision recorded as memory #26",
# "handoff updated") is noise by definition — the fact is in the DB already.
# U+FFFD marks pre-0.5.1 mojibake transcripts; those sentences are unusable.
_NOISE = re.compile(
    r"(?i)pami[ęe]ci\s*\(?#\d+|memory\s*#\d+|handoff\W{0,8}(?:zaktualizowan|updated)|"
    r"zapisan[ae] w pami|zapisuj\w*\W{0,16}do pami|saved (?:to|in) memory|�")


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [" ".join(p.split()) for p in parts if p.strip()]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[\w][\w-]{2,}", text.lower())}


def _known(candidate: str, corpora: list[set[str]]) -> bool:
    """True when the candidate mostly repeats an existing text (word Jaccard)."""
    cw = _words(candidate)
    if not cw:
        return True
    for kw in corpora:
        inter = len(cw & kw)
        if inter and inter / len(cw | kw) > 0.6:
            return True
    return False


def _assistant_texts(lines: list[str]) -> list[tuple[Optional[str], str]]:
    """(session_id, text) for each assistant text block in a transcript."""
    out: list[tuple[Optional[str], str]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") != "assistant":
            continue
        content = (entry.get("message") or {}).get("content")
        blocks = content if isinstance(content, list) else []
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                out.append((entry.get("sessionId"), str(b["text"])))
    return out


def _drop_known_by_vector(conn, pending: list[tuple[str, Optional[str], str]],
                          cfg: dict) -> list[tuple[str, Optional[str], str]]:
    """Filter out candidates whose embedding sits too close to an active
    memory — paraphrases word overlap cannot catch. Best-effort: with no
    provider (or a failing one) the Jaccard-only result stands."""
    try:
        vecs = embed_passages_cached(conn, [sent for sent, _s, _f in pending], cfg=cfg,
                                     embed_fn=embed_texts)
    except EmbedError:
        return pending
    if not vecs:
        return pending
    kept = []
    for item, vec in zip(pending, vecs):
        near = _nearest_active(conn, vec)
        if near is not None and near[1] >= _KNOWN_VEC_THRESHOLD:
            continue
        kept.append(item)
    return kept


def scan(conn: sqlite3.Connection, root: Path, *, max_files: int = 20,
         cfg: Optional[dict] = None) -> int:
    """Mine transcripts into capture_queue; returns how many candidates landed.

    Dedups against existing memories, open/decided candidates and within the
    scan itself — first by word overlap, then by embedding similarity (one
    batched call per scan). Scanning is idempotent — rerunning adds nothing.
    """
    tdir = transcript_dir(root)
    if not tdir.is_dir():
        return 0
    cfg = cfg or load_config()
    corpora = [_words(r["content"]) for r in conn.execute(
        "SELECT content FROM memories")]
    corpora += [_words(r["content"]) for r in conn.execute(
        "SELECT content FROM capture_queue")]
    files = sorted(tdir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime,
                   reverse=True)[:max_files]
    pending: list[tuple[str, Optional[str], str]] = []
    for f in files:
        try:
            lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for session_id, text in _assistant_texts(lines):
            for sent in _sentences(text):
                if not (_MIN_LEN <= len(sent) <= _MAX_LEN):
                    continue
                if not _MARKERS.search(sent) or _NOISE.search(sent):
                    continue
                if _known(sent, corpora):
                    continue
                pending.append((sent, session_id, f.name))
                corpora.append(_words(sent))
    if pending:
        pending = _drop_known_by_vector(conn, pending, cfg)
    for sent, session_id, fname in pending:
        conn.execute("INSERT INTO capture_queue (content, session_id, transcript) "
                     "VALUES (?, ?, ?)", (sent, session_id, fname))
    conn.commit()
    return len(pending)


def expire_stale(conn: sqlite3.Connection, days: int = _EXPIRE_DAYS) -> int:
    """Default-reject: open candidates older than *days* flip to 'expired'."""
    cur = conn.execute(
        "UPDATE capture_queue SET status = 'expired', decided_at = datetime('now') "
        "WHERE status = 'open' AND created_at < datetime('now', ?)",
        (f"-{int(days)} days",))
    conn.commit()
    return cur.rowcount


def open_candidates(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM capture_queue WHERE status = 'open' ORDER BY id").fetchall()


def decide(conn: sqlite3.Connection, cid: int, status: str) -> Optional[sqlite3.Row]:
    """Mark candidate *cid* accepted/rejected; returns its row or None."""
    row = conn.execute("SELECT * FROM capture_queue WHERE id = ? AND status = 'open'",
                       (cid,)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE capture_queue SET status = ?, decided_at = datetime('now') "
                 "WHERE id = ?", (status, cid))
    conn.commit()
    return row
