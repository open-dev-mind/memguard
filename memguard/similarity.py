"""Read-only pairwise-similarity diagnostic (WP7 follow-up to memory #49).

The panel unanimously rejected automatic memory clustering (G2/K4/Gm3):
real data showed the "related" cosine band is almost entirely legitimate
cause/effect or complementary facts, not duplicates, and merging them would
destroy that structure for zero measured benefit. This module is the one
piece of the idea that survived — surfacing candidate pairs for a HUMAN (or
an agent acting on human instruction) to consider `memguard supersede` on.
It never merges, rewrites, or deletes anything itself.
"""

from __future__ import annotations

import sqlite3
from typing import NamedTuple

from memguard.db import blob_to_vec, cosine


class SimilarPair(NamedTuple):
    score: float
    id_a: int
    content_a: str
    id_b: int
    content_b: str


def find_pairs(conn: sqlite3.Connection, *, min_score: float = 0.7,
               max_score: float = 0.80, limit: int = 20) -> list[SimilarPair]:
    """All-pairs cosine over active embedded memories, sorted best-first.

    *max_score* defaults just under memory.py's near-dup hint threshold
    (0.8): a pair at or above that already got a "may supersede #N" nudge
    at write time, so re-surfacing it here would be noise. This tool exists
    for what write-time dedup structurally cannot catch — two memories
    written at different times, in different words, where one has quietly
    gone stale.
    """
    rows = conn.execute(
        "SELECT id, content, embedding FROM memories WHERE embedding IS NOT NULL "
        "AND id NOT IN (SELECT supersedes_id FROM memories WHERE supersedes_id IS NOT NULL)"
    ).fetchall()
    vecs = [(r["id"], r["content"], blob_to_vec(r["embedding"])) for r in rows]
    pairs: list[SimilarPair] = []
    for i, (id_a, content_a, vec_a) in enumerate(vecs):
        for id_b, content_b, vec_b in vecs[i + 1:]:
            score = cosine(vec_a, vec_b)
            if min_score <= score < max_score:
                pairs.append(SimilarPair(score, id_a, content_a, id_b, content_b))
    pairs.sort(key=lambda p: p.score, reverse=True)
    return pairs[:limit]


def format_pairs(pairs: list[SimilarPair]) -> str:
    if not pairs:
        return ("No candidate pairs above the threshold - memory looks well "
                "curated (or the sample is still too small to tell).")
    lines = [f"{len(pairs)} candidate pair(s) - review manually, nothing here "
            f"is applied automatically:"]
    for p in pairs:
        snippet_a = " ".join(p.content_a.split())[:70]
        snippet_b = " ".join(p.content_b.split())[:70]
        lines.append(f"\n{p.score:.2f}  #{p.id_a} vs #{p.id_b}")
        lines.append(f"      #{p.id_a}: {snippet_a}")
        lines.append(f"      #{p.id_b}: {snippet_b}")
        lines.append("      -> if one replaces the other: "
                     "memguard supersede <newer_id> <older_id>")
    return "\n".join(lines)
