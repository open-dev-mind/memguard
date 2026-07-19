"""DB layer: schema, FTS triggers, root discovery, vector helpers."""

from __future__ import annotations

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
