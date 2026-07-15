"""WP3 memory lifecycle: schema migration, provenance, superseding (hidden
from recall, kept in history), near-duplicate hints, anchors + orphan check,
and [[#N]] 1-hop link expansion. Embeddings are faked so it stays offline."""

from __future__ import annotations

import sqlite3

from click.testing import CliRunner

from memguard import db, doctor
from memguard import memory as mem
from memguard.cli import cli

_CFG = {"embedding": {"provider": "fake"}}  # truthy; embed_texts is monkeypatched


def _const_embed(texts, *, input_type="query", cfg=None):
    """Every text maps to the same unit vector -> cosine 1.0 between any pair."""
    return [[1.0, 0.0, 0.0] for _ in texts]


def _invoke(args, input=None):
    return CliRunner().invoke(cli, args, input=input, catch_exceptions=False)


# --- migration ------------------------------------------------------------- #

def test_connect_migrates_old_db(tmp_path):
    p = tmp_path / "old.db"
    old = sqlite3.connect(p)
    old.executescript("CREATE TABLE memories (id INTEGER PRIMARY KEY, "
                      "type TEXT, content TEXT);")
    old.commit()
    old.close()
    conn = db.connect(p)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(memories)")}
    assert {"source_tool", "session", "supersedes_id", "anchor"} <= cols


def test_migration_is_idempotent(conn):
    before = {r["name"] for r in conn.execute("PRAGMA table_info(memories)")}
    db._migrate(conn)  # second run must not error or duplicate
    after = {r["name"] for r in conn.execute("PRAGMA table_info(memories)")}
    assert before == after


# --- provenance ------------------------------------------------------------ #

def test_provenance_stored(conn):
    rid, _ = mem.add_memory(conn, "auth uses JWT", project=None, embed=False,
                            source_tool="cline", session="s-42")
    row = conn.execute("SELECT source_tool, session FROM memories WHERE id = ?",
                       (rid,)).fetchone()
    assert row["source_tool"] == "cline" and row["session"] == "s-42"


def test_cli_add_tags_source_cli(root):
    _invoke(["add", "we deploy fridays", "--no-embed"])
    row = db.connect().execute("SELECT source_tool FROM memories").fetchone()
    assert row["source_tool"] == "cli"


# --- superseding: hidden from recall, kept in history ---------------------- #

def test_supersede_hides_from_search_and_context(conn):
    old, _ = mem.add_memory(conn, "deploy manually over SSH", embed=False)
    new, _ = mem.add_memory(conn, "deploy via GitHub Actions", embed=False,
                            supersedes=old)
    hits = mem.search(conn, "deploy", mode="fts", cfg=_CFG)
    ids = {r["id"] for r in hits}
    assert new in ids and old not in ids                      # hidden from recall
    ctx = mem.build_context(conn, cfg=_CFG)
    assert "GitHub Actions" in ctx and "over SSH" not in ctx
    assert conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 2  # kept


def test_mark_supersedes_after_the_fact(conn):
    a, _ = mem.add_memory(conn, "cache in redis", embed=False)
    b, _ = mem.add_memory(conn, "cache in memcached", embed=False)
    mem.mark_supersedes(conn, b, a)
    ids = {r["id"] for r in mem.search(conn, "cache", mode="fts", cfg=_CFG)}
    assert ids == {b}


# --- near-duplicate detection (faked embeddings) --------------------------- #

def test_near_duplicate_hint_fires(conn, monkeypatch):
    # the hint band is [supersede_threshold, noop_threshold): similar but not
    # identical — identical vectors are a NOOP now, not a hint
    monkeypatch.setattr(mem, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    first, _ = mem.add_memory(conn, "auth uses JWT tokens", cfg=_CFG, embed=True)
    monkeypatch.setattr(mem, "embed_texts", lambda texts, **kw: [[0.93, 0.3676]])
    seen = []
    mem.add_memory(conn, "authentication is JWT based", cfg=_CFG, embed=True,
                   on_near=lambda row, score: seen.append((row["id"], score)))
    assert seen and seen[0][0] == first and 0.9 <= seen[0][1] < 0.97


def test_no_hint_when_supersedes_explicit(conn, monkeypatch):
    monkeypatch.setattr(mem, "embed_texts", _const_embed)
    first, _ = mem.add_memory(conn, "auth uses JWT", cfg=_CFG, embed=True)
    seen = []
    mem.add_memory(conn, "auth uses OAuth now", cfg=_CFG, embed=True, supersedes=first,
                   on_near=lambda *a: seen.append(a))
    assert seen == []  # explicit supersede skips the advisory hint


# --- anchors + orphan check ------------------------------------------------ #

def test_anchor_orphaned_glob(tmp_path):
    (tmp_path / "real.py").write_text("x = 1", encoding="utf-8")
    assert doctor._anchor_orphaned(tmp_path, "*.py") is False
    assert doctor._anchor_orphaned(tmp_path, "nope/*.py") is True


def test_anchor_orphaned_grep(tmp_path):
    (tmp_path / "app.py").write_text("SECRET_TOKEN = 'x'", encoding="utf-8")
    assert doctor._anchor_orphaned(tmp_path, "grep:SECRET_TOKEN") is False
    assert doctor._anchor_orphaned(tmp_path, "grep:NOT_THERE_AT_ALL") is True


def test_doctor_flags_orphaned_anchor(root, conn):
    mem.add_memory(conn, "see the parser", embed=False, anchor="src/parser/*.py")
    check = doctor._check_anchors(root, conn)
    assert check.status == doctor.WARN and "#1" in check.detail


def test_absolute_anchor_does_not_crash_doctor(tmp_path):
    """Path.glob rejects absolute patterns; doctor must degrade, not crash."""
    real = tmp_path / "real.py"
    real.write_text("x = 1", encoding="utf-8")
    assert doctor._anchor_orphaned(tmp_path, str(real)) is False
    assert doctor._anchor_orphaned(tmp_path, str(tmp_path / "missing.py")) is True


# --- [[#N]] link expansion ------------------------------------------------- #

def test_context_pulls_linked_neighbour(conn):
    base, _ = mem.add_memory(conn, "base fact about the auth subsystem", embed=False)
    mem.add_memory(conn, f"tokens are signed with RS256 [[#{base}]]", embed=False)
    ctx = mem.build_context(conn, query="RS256", cfg=_CFG)
    assert "RS256" in ctx
    assert "auth subsystem" in ctx and "-> " in ctx  # neighbour pulled 1-hop


def test_mcp_supersede_roundtrip(conn):
    from memguard import mcp
    a, _ = mem.add_memory(conn, "old decision", embed=False)
    b, _ = mem.add_memory(conn, "new decision", embed=False)
    res = mcp._dispatch_tool("memory_supersede", {"new_id": b, "old_id": a}, conn, cfg={})
    assert res["isError"] is False
    assert {r["id"] for r in mem.search(conn, "decision", mode="fts", cfg=_CFG)} == {b}
