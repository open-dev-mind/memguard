"""Memory core: add, search modes, hybrid RRF, context budget, stats, gc."""

from __future__ import annotations

import pytest

from memguard import memory
from memguard.db import vec_to_blob


def _add(conn, content, mtype="decision", cfg=None, **kw):
    return memory.add_memory(conn, content, mtype, cfg=cfg or {"embedding":
                             {"provider": "none"}}, **kw)


def test_add_and_fts_search(conn, cfg):
    _add(conn, "We use the Factory pattern for AI engines", "architecture", cfg)
    _add(conn, "SQLite WAL for concurrency", "decision", cfg)
    rows = memory.search(conn, "factory pattern", mode="fts", cfg=cfg)
    assert len(rows) == 1 and "Factory" in rows[0]["content"]


def test_add_rejects_empty(conn, cfg):
    with pytest.raises(ValueError):
        _add(conn, "   ", cfg=cfg)


def test_concurrent_add_memory_does_not_duplicate_past_dedup(root, monkeypatch):
    """worktree deferral (c) from #39: BEGIN IMMEDIATE must close the TOCTOU
    race between the near-duplicate check and the insert. Two independent
    connections to the SAME file (simulating two AI CLI sessions / worktree
    agents) race to save near-identical content; without the fix, a small
    delay inside the dedup check reliably lets both see "no duplicate"."""
    import threading
    import time

    from memguard import db as db_mod

    path = root / db_mod.DIR_NAME / db_mod.DB_NAME
    db_mod.connect(path).close()  # ensure the file + schema exist before threads race
    cfg = {"embedding": {"provider": "local"}}
    monkeypatch.setattr(memory, "embed_texts", lambda texts, **kw: [[1.0, 0.0] for _ in texts])

    orig_nearest = memory._nearest_active

    def slow_nearest_active(conn, vec, **kw):
        result = orig_nearest(conn, vec, **kw)
        time.sleep(0.15)  # widen the window a broken implementation would race in
        return result

    monkeypatch.setattr(memory, "_nearest_active", slow_nearest_active)

    errors: list[Exception] = []

    def worker():
        # sqlite3 connections are not cross-thread safe - each worker opens its
        # own, matching the real scenario of two separate AI CLI processes.
        try:
            conn = db_mod.connect(path)
            try:
                memory.add_memory(conn, "the exact same concurrent fact", "decision", cfg=cfg)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - surfaced via errors list below
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors, errors
    conn = db_mod.connect(path)
    count = conn.execute(
        "SELECT COUNT(*) AS n FROM memories WHERE content = ?",
        ("the exact same concurrent fact",)).fetchone()["n"]
    conn.close()
    assert count == 1


def test_search_type_filter(conn, cfg):
    _add(conn, "endpoint convention returns json", "convention", cfg)
    _add(conn, "endpoint decision uses fastapi", "decision", cfg)
    rows = memory.search(conn, "endpoint", mode="fts", mtype="decision", cfg=cfg)
    assert [r["type"] for r in rows] == ["decision"]


def test_search_quotes_hostile_input(conn, cfg):
    _add(conn, "sane content", cfg=cfg)
    # FTS5 operators must not crash the query
    assert memory.search(conn, 'AND OR NOT "unbalanced', mode="fts", cfg=cfg) is not None


def test_search_touches_access_stats(conn, cfg):
    rid, _ = _add(conn, "recallable fact", cfg=cfg)
    memory.search(conn, "recallable", mode="fts", cfg=cfg)
    row = conn.execute("SELECT access_count FROM memories WHERE id = ?", (rid,)).fetchone()
    assert row["access_count"] == 1


def test_hybrid_degrades_to_fts_without_embeddings(conn, cfg):
    _add(conn, "hybrid fallback works", cfg=cfg)
    rows = memory.search(conn, "hybrid fallback", mode="hybrid", cfg=cfg)
    assert len(rows) == 1


def test_vector_search_ranks_by_cosine(conn, cfg, monkeypatch):
    _add(conn, "vector one", cfg=cfg)
    _add(conn, "vector two", cfg=cfg)
    conn.execute("UPDATE memories SET embedding = ? WHERE content = 'vector one'",
                 (vec_to_blob([1.0, 0.0]),))
    conn.execute("UPDATE memories SET embedding = ? WHERE content = 'vector two'",
                 (vec_to_blob([0.0, 1.0]),))
    conn.commit()
    monkeypatch.setattr(memory, "embed_texts", lambda texts, input_type, cfg: [[1.0, 0.05]])
    rows = memory.search(conn, "unrelated words", mode="vector", cfg=cfg)
    assert rows[0]["content"] == "vector one"


def test_hybrid_rrf_merges_both_rankings(conn, cfg, monkeypatch):
    _add(conn, "alpha only fts match", cfg=cfg)
    rid, _ = _add(conn, "semantic twin", cfg=cfg)
    conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                 (vec_to_blob([1.0, 0.0]), rid))
    conn.commit()
    monkeypatch.setattr(memory, "embed_texts", lambda texts, input_type, cfg: [[1.0, 0.0]])
    rows = memory.search(conn, "alpha", mode="hybrid", cfg=cfg)
    contents = [r["content"] for r in rows]
    assert "alpha only fts match" in contents and "semantic twin" in contents


def test_context_respects_budget(conn, cfg):
    for i in range(30):
        _add(conn, f"decision number {i} with some padding text", cfg=cfg)
    block = memory.build_context(conn, budget=60, cfg=cfg)
    from memguard.tokens import count_tokens
    assert block and count_tokens(block) <= 75  # header + a few lines, near budget


def test_context_empty_db_returns_empty(conn, cfg):
    assert memory.build_context(conn, budget=500, cfg=cfg) == ""


def test_context_with_query_uses_search(conn, cfg):
    _add(conn, "postgres is the primary database", "architecture", cfg)
    _add(conn, "totally unrelated frontend fact", "convention", cfg)
    block = memory.build_context(conn, budget=400, query="postgres database", cfg=cfg)
    assert "postgres" in block and "frontend" not in block


def test_stats_counts(conn, cfg):
    _add(conn, "a", "decision", cfg)
    _add(conn, "b", "convention", cfg)
    st = memory.stats(conn)
    assert st["total"] == 2 and st["by_type"]["decision"] == 1


def test_reembed_backfills_vectorless(conn, cfg, monkeypatch):
    _add(conn, "stored keyless", cfg=cfg)
    rid, _ = _add(conn, "already vectorised", cfg=cfg)
    conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                 (vec_to_blob([9.0, 9.0]), rid))
    conn.commit()
    monkeypatch.setattr(memory, "embed_texts",
                        lambda texts, input_type, cfg: [[1.0, 0.0] for _ in texts])
    assert memory.reembed(conn, cfg=cfg) == (1, 1)
    assert memory.stats(conn)["embedded"] == 2
    # the pre-existing vector was left alone
    row = conn.execute("SELECT embedding FROM memories WHERE id = ?", (rid,)).fetchone()
    assert row["embedding"] == vec_to_blob([9.0, 9.0])


def test_reembed_all_refreshes_everything(conn, cfg, monkeypatch):
    rid, _ = _add(conn, "vector from the old model", cfg=cfg)
    conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                 (vec_to_blob([9.0, 9.0]), rid))
    conn.commit()
    monkeypatch.setattr(memory, "embed_texts",
                        lambda texts, input_type, cfg: [[1.0, 0.0] for _ in texts])
    assert memory.reembed(conn, cfg=cfg, only_missing=False) == (1, 1)
    row = conn.execute("SELECT embedding FROM memories WHERE id = ?", (rid,)).fetchone()
    assert row["embedding"] == vec_to_blob([1.0, 0.0])


def test_reembed_without_provider_is_noop(conn, cfg):
    _add(conn, "stays vectorless", cfg=cfg)
    assert memory.reembed(conn, cfg=cfg) == (0, 1)
    assert memory.stats(conn)["embedded"] == 0


def test_gc_preview_and_delete(conn, cfg):
    rid, _ = _add(conn, "ancient unused memory", cfg=cfg)
    conn.execute("UPDATE memories SET created_at = datetime('now', '-200 days') WHERE id = ?",
                 (rid,))
    conn.commit()
    rows = memory.gc_candidates(conn, 90)
    assert [r["id"] for r in rows] == [rid]
    assert memory.gc_delete(conn, [rid]) == 1
    assert memory.stats(conn)["total"] == 0


def test_gc_spares_recently_accessed(conn, cfg):
    rid, _ = _add(conn, "old but loved", cfg=cfg)
    conn.execute("UPDATE memories SET created_at = datetime('now', '-200 days'), "
                 "access_count = 5, accessed_at = datetime('now') WHERE id = ?", (rid,))
    conn.commit()
    assert memory.gc_candidates(conn, 90) == []


def test_get_memory_and_superseded_by(conn, cfg):
    a, _ = _add(conn, "old auth decision", cfg=cfg)
    b, _ = _add(conn, "new auth decision", cfg=cfg, supersedes=a)
    assert memory.get_memory(conn, a)["content"] == "old auth decision"
    assert memory.get_memory(conn, 999) is None
    assert memory.superseded_by(conn, a) == b
    assert memory.superseded_by(conn, b) is None


def test_recall_log_roundtrip_and_prune(conn):
    assert memory.recalled(conn, "s1") == set()
    memory.log_recall(conn, "s1", [("project", 1), ("user", 2)])
    memory.log_recall(conn, "s1", [("project", 1)])  # idempotent re-log
    assert memory.recalled(conn, "s1") == {("project", 1), ("user", 2)}
    assert memory.recalled(conn, "s2") == set()
    assert memory.recalled(conn, "") == set()
    # entries from long-gone sessions are pruned on the next write
    conn.execute("UPDATE recall_log SET created_at = datetime('now', '-30 days')")
    conn.commit()
    memory.log_recall(conn, "s2", [("project", 3)])
    assert memory.recalled(conn, "s1") == set()
    assert memory.recalled(conn, "s2") == {("project", 3)}


def test_build_context_query_uses_or_semantics(conn, cfg):
    # question #2: a natural-language query must not require every word to match
    _add(conn, "auth uses JWT tokens, not sessions", cfg=cfg)
    block = memory.build_context(conn, query="how does auth work in this app?", cfg=cfg)
    assert "JWT" in block


def _add_vec(conn, cfg, content, vec, monkeypatch, **kw):
    monkeypatch.setattr(memory, "embed_texts", lambda texts, **_kw: [vec])
    return memory.add_memory(conn, content, cfg=cfg, **kw)


def test_add_noop_skips_near_identical_memory(conn, cfg, monkeypatch):
    noop, near = [], []
    a, _ = _add_vec(conn, cfg, "auth uses JWT", [1.0, 0.0], monkeypatch)
    b, embedded = _add_vec(conn, cfg, "auth uses JWT tokens", [0.999, 0.0447],
                           monkeypatch,  # cosine ~0.999 >= 0.97
                           on_noop=lambda row, s: noop.append((row["id"], s)),
                           on_near=lambda row, s: near.append(row["id"]))
    assert b == a and embedded is True          # existing id returned
    assert noop and noop[0][0] == a and noop[0][1] >= 0.97
    assert not near                              # noop wins over the hint
    assert memory.stats(conn)["total"] == 1      # nothing was inserted


def test_add_between_thresholds_inserts_with_supersede_hint(conn, cfg, monkeypatch):
    near = []
    a, _ = _add_vec(conn, cfg, "auth uses JWT", [1.0, 0.0], monkeypatch)
    b, _ = _add_vec(conn, cfg, "auth uses JWT via cookies", [0.93, 0.3676],
                    monkeypatch,  # cosine ~0.93: > supersede 0.9, < noop 0.97
                    on_near=lambda row, s: near.append(row["id"]))
    assert b != a and near == [a]
    assert memory.stats(conn)["total"] == 2


def test_add_explicit_supersedes_bypasses_noop(conn, cfg, monkeypatch):
    a, _ = _add_vec(conn, cfg, "old fact", [1.0, 0.0], monkeypatch)
    b, _ = _add_vec(conn, cfg, "old fact", [1.0, 0.0], monkeypatch, supersedes=a)
    assert b != a and memory.superseded_by(conn, a) == b


def test_embedding_input_is_truncated_for_long_memories(conn, monkeypatch):
    """nv-embedqa rejects >512 tokens; long memories embed their head instead
    of aborting (add) or failing the whole run (reembed)."""
    from memguard import memory as memory_mod
    seen = []

    def fake_embed(texts, **kw):
        seen.extend(texts)
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(memory_mod, "embed_texts", fake_embed)
    long_content = "decyzja architektoniczna " + "szczegół " * 400
    memory.add_memory(conn, long_content, "decision", cfg={"embedding": {"provider": "local"}})
    assert all(len(t) <= memory_mod._EMBED_MAX_CHARS for t in seen)
    conn.execute("UPDATE memories SET embedding = NULL")
    conn.commit()
    seen.clear()
    updated, total = memory.reembed(conn, cfg={"embedding": {"provider": "local"}})
    assert updated == total == 1
    assert all(len(t) <= memory_mod._EMBED_MAX_CHARS for t in seen)


def test_warns_when_content_exceeds_embedding_limit(conn, monkeypatch):
    from memguard import memory as memory_mod
    monkeypatch.setattr(memory_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    warnings = []
    long_content = "decyzja architektoniczna " + "szczegol " * 400
    assert len(long_content) > memory_mod._EMBED_MAX_CHARS
    memory.add_memory(conn, long_content, "decision",
                      cfg={"embedding": {"provider": "local"}}, warn=warnings.append)
    assert len(warnings) == 1
    assert "embedding limit" in warnings[0] and "splitting" in warnings[0]


def test_no_truncation_warning_for_short_content(conn, monkeypatch):
    from memguard import memory as memory_mod
    monkeypatch.setattr(memory_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    warnings = []
    memory.add_memory(conn, "short fact", "decision",
                      cfg={"embedding": {"provider": "local"}}, warn=warnings.append)
    assert warnings == []
