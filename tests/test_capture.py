"""Passive capture: mining, dedup, default-reject expiry, review decisions."""

from __future__ import annotations

import json

from memguard import capture, roi
from memguard import memory as mem

_CFG = {"embedding": {"provider": "none"}}


def _assistant(text, session="s1"):
    return json.dumps({"type": "assistant", "sessionId": session,
                       "message": {"content": [{"type": "text", "text": text}]}})


def _write_transcript(root, lines, name="t1.jsonl"):
    tdir = roi.transcript_dir(root)
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / name).write_text("\n".join(lines), encoding="utf-8")


def test_scan_extracts_decision_sentences(root, conn):
    _write_transcript(root, [
        _assistant("We decided to use SQLite for storage because it is boring "
                   "and reliable. The weather is nice today."),
        _assistant("Just reading some files now."),
    ])
    added = capture.scan(conn, root)
    assert added == 1
    rows = capture.open_candidates(conn)
    assert len(rows) == 1 and "SQLite" in rows[0]["content"]
    assert rows[0]["session_id"] == "s1"


def test_scan_is_idempotent(root, conn):
    _write_transcript(root, [_assistant(
        "We decided to use SQLite for storage because it is boring and reliable.")])
    assert capture.scan(conn, root) == 1
    assert capture.scan(conn, root) == 0          # same sentence -> deduped


def test_scan_skips_facts_already_in_memory(root, conn):
    mem.add_memory(conn, "we decided to use SQLite for storage because it is "
                         "boring and reliable", "decision", cfg=_CFG)
    _write_transcript(root, [_assistant(
        "We decided to use SQLite for storage because it is boring and reliable.")])
    assert capture.scan(conn, root) == 0


def test_scan_polish_markers(root, conn):
    _write_transcript(root, [_assistant(
        "Zdecydowaliśmy się na bibliotekę click do CLI, bo ma najlepsze API.")])
    assert capture.scan(conn, root) == 1


def test_scan_without_transcripts_is_quiet(root, conn):
    assert capture.scan(conn, root) == 0


def test_accept_and_reject_flow(root, conn):
    _write_transcript(root, [_assistant(
        "We decided to use SQLite for storage because it is boring and reliable.")])
    capture.scan(conn, root)
    row = capture.open_candidates(conn)[0]
    assert capture.decide(conn, row["id"], "accepted") is not None
    assert capture.decide(conn, row["id"], "rejected") is None   # no longer open
    assert capture.open_candidates(conn) == []


def test_expire_stale_default_rejects(root, conn):
    conn.execute("INSERT INTO capture_queue (content, created_at) "
                 "VALUES ('old candidate', datetime('now', '-30 days'))")
    conn.execute("INSERT INTO capture_queue (content) VALUES ('fresh candidate')")
    conn.commit()
    assert capture.expire_stale(conn) == 1
    rows = capture.open_candidates(conn)
    assert len(rows) == 1 and rows[0]["content"] == "fresh candidate"


def test_vector_gate_drops_paraphrase_of_saved_fact(root, conn, monkeypatch):
    """Word Jaccard misses reworded facts; the embedding gate catches them."""
    from memguard import memory as memory_mod
    monkeypatch.setattr(memory_mod, "embed_texts", lambda t, **k: [[1.0, 0.0]])
    mem.add_memory(conn, "storage engine: SQLite, chosen for reliability",
                   "decision", cfg=_CFG)
    _write_transcript(root, [
        _assistant("We decided to use SQLite for storage because it is boring "
                   "and reliable."),                       # paraphrase -> vec [1,0]
        _assistant("We decided to use pytest for the entire testing story."),
    ])

    def fake_embed(texts, **kw):
        return [[1.0, 0.0] if "SQLite" in t else [0.0, 1.0] for t in texts]

    monkeypatch.setattr(capture, "embed_texts", fake_embed)
    assert capture.scan(conn, root) == 1
    rows = capture.open_candidates(conn)
    assert len(rows) == 1 and "pytest" in rows[0]["content"]


def test_vector_gate_failure_falls_back_to_jaccard_only(root, conn, monkeypatch):
    from memguard.embed import EmbedError
    monkeypatch.setattr(capture, "embed_texts",
                        lambda *a, **k: (_ for _ in ()).throw(EmbedError("down")))
    _write_transcript(root, [_assistant(
        "We decided to use SQLite for storage because it is boring and reliable.")])
    assert capture.scan(conn, root) == 1


def test_vector_gate_skipped_without_provider(root, conn, monkeypatch):
    monkeypatch.setattr(capture, "embed_texts", lambda *a, **k: None)
    _write_transcript(root, [_assistant(
        "We decided to use SQLite for storage because it is boring and reliable.")])
    assert capture.scan(conn, root) == 1
