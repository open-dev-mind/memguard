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
