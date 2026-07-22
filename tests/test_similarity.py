"""Read-only pairwise-similarity diagnostic (WP7 follow-up to memory #49):
suggests candidate pairs for manual `supersede`, never merges anything."""

from __future__ import annotations

from memguard import db, memory, similarity


def _seed(conn, cfg, *facts):
    ids = []
    for f in facts:
        mid, _embedded = memory.add_memory(conn, f, "decision", cfg=cfg, embed=False)
        ids.append(mid)
    return ids


def _set_vec(conn, mid, vec):
    conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                 (db.vec_to_blob(vec), mid))
    conn.commit()


def test_find_pairs_only_within_band(conn, cfg):
    a, b, c = _seed(conn, cfg, "auth uses JWT tokens", "auth via JWT sessions",
                    "frontend uses tailwind")
    _set_vec(conn, a, [1.0, 0.0])
    _set_vec(conn, b, [0.8, 0.6])       # cosine 0.8 with a -> in band [0.7, 0.9)
    _set_vec(conn, c, [0.0, 1.0])       # cosine 0.0 with a -> below band
    pairs = similarity.find_pairs(conn, min_score=0.7, max_score=0.9)
    assert len(pairs) == 1
    assert {pairs[0].id_a, pairs[0].id_b} == {a, b}
    assert 0.7 <= pairs[0].score < 0.9


def test_find_pairs_excludes_at_or_above_max_score(conn, cfg):
    a, b = _seed(conn, cfg, "auth uses JWT tokens", "auth uses JWT tokens exactly")
    _set_vec(conn, a, [1.0, 0.0])
    _set_vec(conn, b, [1.0, 0.0])  # cosine 1.0 - already caught by write-time dedup
    pairs = similarity.find_pairs(conn, min_score=0.7, max_score=0.9)
    assert pairs == []


def test_find_pairs_sorted_best_first(conn, cfg):
    a, b, c = _seed(conn, cfg, "fact a", "fact b", "fact c")
    _set_vec(conn, a, [1.0, 0.0])
    _set_vec(conn, b, [0.75, (1 - 0.75 ** 2) ** 0.5])
    _set_vec(conn, c, [0.85, (1 - 0.85 ** 2) ** 0.5])
    pairs = similarity.find_pairs(conn, min_score=0.5, max_score=0.99)
    assert [round(p.score, 2) for p in pairs] == sorted(
        (round(p.score, 2) for p in pairs), reverse=True)


def test_find_pairs_excludes_superseded_memory(conn, cfg):
    a, b = _seed(conn, cfg, "old fact", "old fact restated")
    _set_vec(conn, a, [1.0, 0.0])
    _set_vec(conn, b, [0.8, 0.6])
    memory.mark_supersedes(conn, b, a)  # a is now inactive (superseded by b)
    pairs = similarity.find_pairs(conn, min_score=0.7, max_score=0.9)
    assert pairs == []


def test_find_pairs_respects_limit(conn, cfg):
    ids = _seed(conn, cfg, *[f"fact {i}" for i in range(5)])
    for i, mid in enumerate(ids):
        angle = 0.01 * i  # tiny, monotonically increasing angle -> distinct high scores
        _set_vec(conn, mid, [1.0, angle])
    pairs = similarity.find_pairs(conn, min_score=0.0, max_score=1.0, limit=2)
    assert len(pairs) == 2


def test_format_pairs_empty_is_reassuring():
    text = similarity.format_pairs([])
    assert "No candidate pairs" in text


def test_format_pairs_shows_supersede_hint():
    pair = similarity.SimilarPair(0.75, 1, "old fact about auth", 2, "newer fact about auth")
    text = similarity.format_pairs([pair])
    assert "#1" in text and "#2" in text
    assert "memguard supersede" in text
