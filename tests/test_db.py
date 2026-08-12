"""DB layer: schema, FTS triggers, root discovery, vector helpers."""

from __future__ import annotations

import sqlite3

import pytest

from memguard import db


def test_connect_creates_schema(conn):
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','trigger')")}
    assert "memories" in tables and "memories_ai" in tables
    assert "greeted_sessions" in tables


def test_fts_stays_in_sync(conn):
    cur = conn.execute("INSERT INTO memories (content) VALUES ('alpha beta')")
    rid = cur.lastrowid
    conn.commit()
    hit = conn.execute("SELECT rowid FROM memories_fts WHERE memories_fts MATCH 'alpha'")
    assert hit.fetchone()["rowid"] == rid
    conn.execute("UPDATE memories SET content = 'gamma' WHERE id = ?", (rid,))
    conn.commit()
    assert not conn.execute(
        "SELECT rowid FROM memories_fts WHERE memories_fts MATCH 'alpha'").fetchall()
    conn.execute("DELETE FROM memories WHERE id = ?", (rid,))
    conn.commit()
    assert not conn.execute(
        "SELECT rowid FROM memories_fts WHERE memories_fts MATCH 'gamma'").fetchall()


def test_find_root_walks_up(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    (tmp_path / db.DIR_NAME).mkdir()
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert db.find_root(nested) == tmp_path


def test_find_root_none_without_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    assert db.find_root(tmp_path) is None


def test_find_root_skips_user_store(tmp_path, monkeypatch):
    """~/.memguard (the user-scoped store) must never resolve as a project."""
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    monkeypatch.setenv("MEMGUARD_HOME", str(tmp_path))
    (tmp_path / db.DIR_NAME).mkdir()
    below = tmp_path / "projects" / "x"
    below.mkdir(parents=True)
    assert db.find_root(below) is None
    # a real project between start and home still wins
    (below / db.DIR_NAME).mkdir()
    assert db.find_root(below) == below


def test_connect_no_create_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        db.connect(tmp_path / "nope" / "memory.db", create=False)


def test_vector_roundtrip_and_cosine():
    v = [0.5, -1.0, 2.0]
    assert db.blob_to_vec(db.vec_to_blob(v)) == pytest.approx(v)
    assert db.cosine([1, 0], [1, 0]) == pytest.approx(1.0)
    assert db.cosine([1, 0], [0, 1]) == pytest.approx(0.0)
    assert db.cosine([], [1.0]) == 0.0
    assert db.cosine([1.0, 2.0], [1.0]) == 0.0


def test_migrates_single_column_fts_and_keeps_old_rows_indexed(tmp_path):
    """fts5 has no ADD COLUMN, so the index is dropped and rebuilt — a
    pre-intent store must come out searchable, not empty."""
    path = tmp_path / ".memguard" / "memory.db"
    path.parent.mkdir()
    old = sqlite3.connect(str(path))
    old.executescript(
        "CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "type TEXT NOT NULL DEFAULT 'decision', content TEXT NOT NULL, project TEXT, "
        "tags TEXT, embedding BLOB, created_at TEXT NOT NULL DEFAULT (datetime('now')), "
        "accessed_at TEXT, access_count INTEGER NOT NULL DEFAULT 0);"
        "CREATE VIRTUAL TABLE memories_fts USING fts5("
        "content, content='memories', content_rowid='id');"
        "CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN "
        "INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    old.execute("INSERT INTO memories (content) VALUES ('the retry loop deadlocks')")
    old.commit()
    old.close()

    conn = db.connect(path)
    assert {r["name"] for r in conn.execute("PRAGMA table_info(memories_fts)")} == {
        "content", "intent"}
    assert conn.execute(
        "SELECT rowid FROM memories_fts WHERE memories_fts MATCH 'deadlocks'"
    ).fetchone()["rowid"] == 1
    # and the rebuilt triggers keep feeding both columns
    conn.execute("INSERT INTO memories (content, intent) VALUES ('x', 'how to vacuum')")
    conn.commit()
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM memories_fts WHERE memories_fts MATCH 'vacuum'"
    ).fetchone()["n"] == 1
    conn.close()


def test_migrates_recall_roi_to_per_channel_rows(tmp_path):
    """`channel` sits in the primary key, so the table is rebuilt. Rows mined
    before the split are kept and labelled 'unknown' — they really did mix both
    channels — and the scan history is dropped so they get re-mined for real."""
    path = tmp_path / ".memguard" / "memory.db"
    path.parent.mkdir()
    old = sqlite3.connect(str(path))
    old.executescript(
        "CREATE TABLE recall_roi (session_id TEXT NOT NULL, "
        "scope TEXT NOT NULL DEFAULT 'project', memory_id INTEGER NOT NULL, "
        "injected INTEGER NOT NULL DEFAULT 1, used INTEGER NOT NULL DEFAULT 0, "
        "tokens INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (session_id, scope, memory_id));"
        "CREATE TABLE roi_scans (session_id TEXT PRIMARY KEY, "
        "file_size INTEGER NOT NULL DEFAULT 0, "
        "scanned_at TEXT NOT NULL DEFAULT (datetime('now')));")
    old.execute("INSERT INTO recall_roi (session_id, memory_id, injected, used, tokens) "
                "VALUES ('s1', 7, 3, 2, 120)")
    old.execute("INSERT INTO roi_scans (session_id, file_size) VALUES ('s1', 4096)")
    old.commit()
    old.close()

    conn = db.connect(path)
    row = conn.execute("SELECT * FROM recall_roi").fetchone()
    assert row["channel"] == "unknown"
    assert (row["injected"], row["used"], row["tokens"]) == (3, 2, 120)
    assert conn.execute("SELECT COUNT(*) AS n FROM roi_scans").fetchone()["n"] == 0
    # the new key admits both channels of one memory in one session
    conn.executemany(
        "INSERT INTO recall_roi (session_id, scope, memory_id, channel, injected) "
        "VALUES (?, 'project', 9, ?, 1)", [("s2", "recall"), ("s2", "anchor")])
    conn.commit()
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM recall_roi WHERE memory_id = 9").fetchone()["n"] == 2
    conn.close()


def test_recall_roi_migration_is_idempotent(tmp_path):
    path = tmp_path / ".memguard" / "memory.db"
    path.parent.mkdir()
    db.connect(path).close()
    conn = db.connect(path)
    conn.execute("INSERT INTO recall_roi (session_id, memory_id, channel) "
                 "VALUES ('s1', 1, 'anchor')")
    conn.commit()
    conn.close()
    conn = db.connect(path)
    assert conn.execute("SELECT COUNT(*) AS n FROM recall_roi").fetchone()["n"] == 1
    conn.close()
