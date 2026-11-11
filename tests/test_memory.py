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


def test_reembed_limit_takes_the_newest_missing_rows(conn, cfg, monkeypatch):
    ids = [_add(conn, f"stored keyless {i}", cfg=cfg)[0] for i in range(4)]
    monkeypatch.setattr(memory, "embed_texts",
                        lambda texts, input_type, cfg: [[1.0, 0.0] for _ in texts])
    assert memory.reembed(conn, cfg=cfg, limit=3) == (3, 3)
    left = conn.execute("SELECT id FROM memories WHERE embedding IS NULL").fetchall()
    assert [r["id"] for r in left] == [ids[0]]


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


def test_warns_that_a_long_entry_cannot_be_superseded_piecemeal(conn, monkeypatch):
    """The tail is searchable now, so the warning names the harm that chunking
    cannot fix: supersedes replaces a whole memory, never one fact inside it."""
    from memguard import memory as memory_mod
    monkeypatch.setattr(memory_mod, "embed_texts",
                        lambda texts, **kw: [[1.0, 0.0]] * len(texts))
    warnings = []
    long_content = "decyzja architektoniczna " + "szczegol " * 400
    assert len(long_content) > memory_mod._EMBED_MAX_CHARS
    memory.add_memory(conn, long_content, "decision",
                      cfg={"embedding": {"provider": "local"}}, warn=warnings.append)
    assert len(warnings) == 1
    assert "passages" in warnings[0] and "supersedes" in warnings[0]


def test_no_truncation_warning_for_short_content(conn, monkeypatch):
    from memguard import memory as memory_mod
    monkeypatch.setattr(memory_mod, "embed_texts",
                        lambda texts, **kw: [[1.0, 0.0]] * len(texts))
    warnings = []
    memory.add_memory(conn, "short fact", "decision",
                      cfg={"embedding": {"provider": "local"}}, warn=warnings.append)
    assert warnings == []


# --- negative knowledge: type `failure` + the intent it is searched by -------

def test_failure_without_intent_is_refused(conn, cfg):
    """The whole point of the type is findability; an intent-less failure is
    a fact nobody will ever retrieve, so it must not enter the store."""
    with pytest.raises(ValueError, match="intent"):
        _add(conn, "mock-fs desynchronises with overlayfs in CI", "failure", cfg)


def test_failure_is_found_by_the_goal_not_by_the_verdict(conn, cfg):
    """The query is 'how do I X', the memory says 'X does not work' — they
    share nothing but the intent, which is why it carries the search."""
    mid, _ = _add(conn, "mock-fs rozjezdza sie z overlayfs w kontenerze CI",
                  "failure", cfg, intent="how to mock the filesystem in tests")
    rows = memory.search(conn, "how to mock the filesystem", mode="fts", cfg=cfg,
                         match_any=True)
    assert [r["id"] for r in rows] == [mid]


def test_a_hit_in_the_intent_outranks_the_same_hit_in_content(conn, cfg):
    """Equal evidence in both columns: the intent hit has to come first, since
    that field was written to match a question and the prose was not."""
    in_content, _ = _add(conn, "the sandbox flag is set by the runner", "decision", cfg)
    in_intent, _ = _add(conn, "the runner flag is set elsewhere", "failure", cfg,
                        intent="how to sandbox the runner")
    rows = memory.search(conn, "sandbox", mode="fts", cfg=cfg)
    assert [r["id"] for r in rows][:2] == [in_intent, in_content]


def test_intent_leads_the_embedded_passage(conn, cfg):
    """Truncation eats the tail, so the affirmative phrasing has to be first."""
    passage = memory._passage("x" * memory._EMBED_MAX_CHARS, "how to rotate the API key")
    assert passage.startswith("how to rotate the API key")
    assert len(passage) == memory._EMBED_MAX_CHARS


def test_prohibition_phrased_intent_warns_but_saves(conn, cfg):
    warned = []
    mid, _ = _add(conn, "it breaks the CI container", "failure", cfg,
                  intent="do not mock the filesystem", warn=warned.append)
    assert mid and any("search surface" in w for w in warned)


def test_display_puts_intent_in_front(conn, cfg):
    _add(conn, "pool_size must stay 1", "failure", cfg,
         intent="how to run the async pool on SQLite")
    row = memory.get_memory(conn, 1)
    assert memory.display(row) == ("how to run the async pool on SQLite -> "
                                   "pool_size must stay 1")


def test_display_tolerates_rows_without_the_column(conn, cfg):
    assert memory.display({"content": "plain  fact"}) == "plain fact"


# --- long entries: the tail must not be invisible to vector search ----------

def _vecs_by_first_word(texts, **_kw):
    """A fake embedder that gives each passage its own direction, so a query
    can be aimed at one passage of a multi-passage memory."""
    out = []
    for t in texts:
        out.append([1.0, 0.0] if "alpha" in t else
                   [0.0, 1.0] if "omega" in t else [0.5, 0.5])
    return out


def test_long_content_is_split_into_several_passages(conn):
    content = ("alpha " * 300) + "\n" + ("omega " * 300)
    passages = memory._passages(content)
    assert len(passages) > 1
    assert all(len(p) <= memory._EMBED_MAX_CHARS for p in passages)
    assert "".join(passages).replace(" ", "") == content.replace(" ", "").replace("\n", "")


def test_passages_cut_on_a_sentence_boundary(conn):
    head, rest = memory._cut("y" * 18 + ". " + "x" * 40, 30)
    assert head == "y" * 18 + "."
    assert rest.startswith("x")


def test_a_break_too_early_in_the_window_is_ignored(conn):
    """Cutting at a break in the first half would leave a stub passage; a hard
    cut at the limit loses less."""
    head, _rest = memory._cut("a. " + "x" * 60, 30)
    assert len(head) == 30


def test_passage_count_is_capped(conn):
    passages = memory._passages("y" * (memory._EMBED_MAX_CHARS * 20))
    assert len(passages) == memory._MAX_PASSAGES


def test_a_query_matching_only_the_tail_still_finds_the_memory(conn, monkeypatch):
    """The regression this whole change exists for: before chunking, anything
    past the cap was stored, FTS-searchable, and in no vector at all."""
    monkeypatch.setattr(memory, "embed_texts", _vecs_by_first_word)
    cfg = {"embedding": {"provider": "local"}}
    mid, _ = memory.add_memory(conn, ("alpha " * 300) + "\n" + ("omega " * 300),
                               "decision", cfg=cfg)
    assert conn.execute("SELECT COUNT(*) AS n FROM memory_chunks WHERE memory_id = ?",
                        (mid,)).fetchone()["n"] >= 1
    scored = memory.vec_scored(conn, [0.0, 1.0])  # aimed at the tail passage
    assert scored[0][0]["id"] == mid and scored[0][1] > 0.99


def test_deleting_a_memory_drops_its_chunks(conn, monkeypatch):
    monkeypatch.setattr(memory, "embed_texts", _vecs_by_first_word)
    mid, _ = memory.add_memory(conn, ("alpha " * 300) + ("omega " * 300), "decision",
                               cfg={"embedding": {"provider": "local"}})
    memory.gc_delete(conn, [mid])
    assert conn.execute("SELECT COUNT(*) AS n FROM memory_chunks").fetchone()["n"] == 0


def test_reembed_backfills_chunks_for_entries_written_before_chunking(conn, monkeypatch):
    """Those rows have a head vector, so `embedding IS NULL` would skip them
    and their tails would stay unsearchable forever."""
    cfg = {"embedding": {"provider": "none"}}
    mid, _ = memory.add_memory(conn, ("alpha " * 300) + ("omega " * 300), "decision",
                               cfg=cfg, embed=False)
    conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                 (vec_to_blob([1.0, 0.0]), mid))
    conn.commit()
    monkeypatch.setattr(memory, "embed_texts", _vecs_by_first_word)
    updated, considered = memory.reembed(conn, cfg={"embedding": {"provider": "local"}})
    assert (updated, considered) == (1, 1)
    assert conn.execute("SELECT COUNT(*) AS n FROM memory_chunks WHERE memory_id = ?",
                        (mid,)).fetchone()["n"] >= 1


def test_reembed_leaves_short_entries_alone(conn, monkeypatch):
    cfg = {"embedding": {"provider": "local"}}
    monkeypatch.setattr(memory, "embed_texts", _vecs_by_first_word)
    memory.add_memory(conn, "alpha short fact", "decision", cfg=cfg)
    assert memory.reembed(conn, cfg=cfg) == (0, 0)


# --- annotate: fixing the metadata that decides findability -----------------

def test_annotate_sets_anchor_and_intent(conn, cfg):
    mid, _ = _add(conn, "pool_size must stay 1", cfg=cfg)
    row = memory.annotate(conn, mid, anchor="src/db.py",
                          intent="how to run an async pool on SQLite")
    assert row["anchor"] == "src/db.py"
    assert row["intent"] == "how to run an async pool on SQLite"


def test_annotate_leaves_unmentioned_fields_alone(conn, cfg):
    mid, _ = _add(conn, "a fact", cfg=cfg, anchor="a.py", intent="how to a")
    row = memory.annotate(conn, mid, mtype="convention")
    assert (row["type"], row["anchor"], row["intent"]) == ("convention", "a.py", "how to a")


def test_annotate_can_clear_a_field(conn, cfg):
    mid, _ = _add(conn, "a fact", cfg=cfg, anchor="gone.py")
    assert memory.annotate(conn, mid, anchor="")["anchor"] is None


def test_annotate_refuses_failure_without_intent(conn, cfg):
    """Same rule as a fresh write - the two paths must not disagree."""
    mid, _ = _add(conn, "this approach broke CI", cfg=cfg)
    with pytest.raises(ValueError, match="intent"):
        memory.annotate(conn, mid, mtype="failure")


def test_annotate_promotes_a_bugfix_to_failure_with_an_intent(conn, cfg):
    mid, _ = _add(conn, "presence in the catalog does not mean callable",
                  "bugfix", cfg)
    row = memory.annotate(conn, mid, mtype="failure",
                          intent="how to pick a model from the vendor catalog")
    assert row["type"] == "failure" and row["intent"]


def test_annotate_drops_the_vector_when_the_intent_changes(conn, monkeypatch):
    """The intent leads the embedded passage, so the old vector describes text
    that no longer exists; the row goes back on reembed's path."""
    monkeypatch.setattr(memory, "embed_texts", lambda texts, **kw: [[1.0, 0.0]] * len(texts))
    cfg = {"embedding": {"provider": "local"}}
    mid, _ = memory.add_memory(conn, "x" * 2500, "decision", cfg=cfg)
    assert conn.execute("SELECT COUNT(*) AS n FROM memory_chunks").fetchone()["n"] > 0
    memory.annotate(conn, mid, intent="how to do the thing")
    row = memory.get_memory(conn, mid)
    assert row["embedding"] is None
    assert conn.execute("SELECT COUNT(*) AS n FROM memory_chunks").fetchone()["n"] == 0


def test_annotate_keeps_the_vector_when_only_the_anchor_changes(conn, monkeypatch):
    monkeypatch.setattr(memory, "embed_texts", lambda texts, **kw: [[1.0, 0.0]] * len(texts))
    mid, _ = memory.add_memory(conn, "a fact", "decision",
                               cfg={"embedding": {"provider": "local"}})
    memory.annotate(conn, mid, anchor="src/x.py")
    assert memory.get_memory(conn, mid)["embedding"] is not None


def test_annotate_unknown_id_is_an_error(conn):
    with pytest.raises(ValueError, match="no memory"):
        memory.annotate(conn, 999, anchor="x.py")


def test_search_falls_back_to_any_word_when_every_word_finds_nothing(conn, cfg):
    """An agent's sentence-long query must not dead-end on one absent word."""
    rid, _ = _add(conn, "reembed after switching the embedding model", cfg=cfg)
    _add(conn, "auth goes through JWT", cfg=cfg)
    hits = memory.search(conn, "embedding model provider dimension change reembed",
                         mode="fts", cfg=cfg)
    assert [h["id"] for h in hits] == [rid]


def test_search_stays_precise_when_every_word_matches_something(conn, cfg):
    both, _ = _add(conn, "deploy with docker compose", cfg=cfg)
    _add(conn, "docker images are built in CI", cfg=cfg)
    hits = memory.search(conn, "docker compose", mode="fts", cfg=cfg)
    assert [h["id"] for h in hits] == [both]
