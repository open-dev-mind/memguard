"""WP5: user scope (~/.memguard) alongside project memory. The fake_home
fixture points ~ at a tmp dir, so the user store is isolated per test."""

from __future__ import annotations

from click.testing import CliRunner

from memguard import db, embed, mcp, scopes
from memguard import memory as mem
from memguard.cli import cli
from memguard.hooks import handle_hook

_CFG = {"embedding": {"provider": "none"}}


def _invoke(args, input=None):
    return CliRunner(mix_stderr=False).invoke(cli, args, input=input, catch_exceptions=False)


def _add_user(text, mtype="preference"):
    uc = scopes.write_conn(None, "user")
    try:
        return mem.add_memory(uc, text, mtype, embed=False, source_tool="test")[0]
    finally:
        uc.close()


# --- routing --------------------------------------------------------------- #

def test_user_db_path_respects_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMGUARD_HOME", str(tmp_path / "custom"))
    assert db.user_db_path() == tmp_path / "custom" / db.DIR_NAME / db.DB_NAME


def test_write_conn_routes_by_scope(root):
    _add_user("user-only fact")
    assert db.user_db_path().exists()
    # project store stays empty
    pconn = db.connect(root / db.DIR_NAME / db.DB_NAME)
    assert pconn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 0


# --- unioned reads --------------------------------------------------------- #

def test_search_unions_and_tags_scopes(root, conn):
    mem.add_memory(conn, "project deploy via actions", "convention", embed=False)
    _add_user("i prefer deploy notes as bullet lists")
    hits = scopes.search(root, "deploy", mode="fts", cfg=_CFG, scope="both")
    by_scope = {r["scope"] for r in hits}
    assert by_scope == {"project", "user"}


def test_search_scope_filters(root, conn):
    mem.add_memory(conn, "project deploy note", embed=False)
    _add_user("user deploy note")
    proj = scopes.search(root, "deploy", mode="fts", cfg=_CFG, scope="project")
    usr = scopes.search(root, "deploy", mode="fts", cfg=_CFG, scope="user")
    assert {r["scope"] for r in proj} == {"project"}
    assert {r["scope"] for r in usr} == {"user"}


def test_context_labels_user_block(root, conn):
    mem.add_memory(conn, "project fact about caching", embed=False)
    _add_user("user fact about caching preferences")
    block = scopes.build_context(root, cfg=_CFG, scope="both")
    assert "# Project memory" in block and "# User memory" in block


# --- CLI ------------------------------------------------------------------- #

def test_cli_add_user_and_search(root):
    _invoke(["add", "always run ruff before commit", "--scope", "user", "--no-embed"])
    out = _invoke(["search", "ruff", "--mode", "fts"]).stdout
    assert "(user)" in out and "ruff" in out
    assert "(user)" in _invoke(["search", "ruff", "--mode", "fts", "--scope", "user"]).stdout
    assert "(no hits)" in _invoke(["search", "ruff", "--mode", "fts", "--scope", "project"]).stdout


def test_cli_supersede_user_scope(root):
    """`supersede --scope user` must hit the user store, not the project DB."""
    a = _add_user("old habit")
    b = _add_user("new habit")
    out = _invoke(["supersede", str(b), str(a), "--scope", "user"]).stdout
    assert "[user]" in out
    uc = scopes.user_conn()
    row = uc.execute("SELECT supersedes_id FROM memories WHERE id = ?", (b,)).fetchone()
    uc.close()
    assert row["supersedes_id"] == a
    # project store untouched (it doesn't even exist as a row source here)
    pconn = db.connect(root / db.DIR_NAME / db.DB_NAME)
    assert pconn.execute(
        "SELECT COUNT(*) AS n FROM memories WHERE supersedes_id IS NOT NULL"
    ).fetchone()["n"] == 0


def test_cli_supersede_user_scope_without_store_errors(root):
    r = CliRunner(mix_stderr=False).invoke(cli, ["supersede", "2", "1", "--scope", "user"])
    assert r.exit_code != 0 and "no user store" in r.stderr


# --- recall hook sees user memory ------------------------------------------ #

def test_recall_includes_user_memory(root):
    _invoke(["init", str(root)])
    _add_user("prefer pytest as the test runner over unittest")
    _code, out, _err = handle_hook(
        "user-prompt-submit", {"cwd": str(root), "prompt": "which test runner should I use?"})
    assert "[user]" in out and "pytest" in out


# --- MCP ------------------------------------------------------------------- #

def test_mcp_add_user_scope_and_search(root, conn):
    add = mcp._dispatch_tool("memory_add",
                             {"content": "my convention: kebab-case files", "scope": "user"},
                             conn, cfg=_CFG)
    assert "in user memory" in add["content"][0]["text"]
    # nothing landed in the project store
    assert conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 0
    res = mcp._dispatch_tool("memory_search", {"query": "kebab-case", "scope": "both"},
                             conn, cfg=_CFG)
    assert "[user]" in res["content"][0]["text"]


# --- WP6: vector recall across scopes --------------------------------------- #

def _set_vec_at(conn, mid, vec):
    conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                 (db.vec_to_blob(vec), mid))
    conn.commit()


def test_recall_hits_none_without_provider(root, conn):
    mem.add_memory(conn, "some project fact", embed=False, cfg=_CFG)
    assert scopes.recall_hits(root, "some fact", cfg=_CFG, limit=3, min_score=0.1) is None


def test_recall_hits_unions_scopes_thresholds_and_sorts(root, conn, monkeypatch):
    pid = mem.add_memory(conn, "project fact", embed=False, cfg=_CFG)[0]
    _set_vec_at(conn, pid, [1.0, 0.0])
    low = mem.add_memory(conn, "unrelated fact", embed=False, cfg=_CFG)[0]
    _set_vec_at(conn, low, [0.0, 1.0])
    uid = _add_user("user fact")
    uc = scopes.user_conn()
    _set_vec_at(uc, uid, [0.9, 0.43589])  # unit-ish vector, cosine 0.9 vs [1,0]
    uc.close()
    monkeypatch.setattr(scopes, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    hits = scopes.recall_hits(root, "anything", cfg=_CFG, limit=5, min_score=0.5)
    assert [(h["scope"], h["id"]) for h in hits] == [("project", pid), ("user", uid)]
    assert hits[0]["score"] > hits[1]["score"] >= 0.5


def test_touch_hits_bumps_only_named_rows(root, conn):
    pid = mem.add_memory(conn, "project fact", embed=False, cfg=_CFG)[0]
    other = mem.add_memory(conn, "other fact", embed=False, cfg=_CFG)[0]
    uid = _add_user("user fact")
    scopes.touch_hits(root, [("project", pid), ("user", uid)])
    assert conn.execute("SELECT access_count FROM memories WHERE id = ?",
                        (pid,)).fetchone()["access_count"] == 1
    assert conn.execute("SELECT access_count FROM memories WHERE id = ?",
                        (other,)).fetchone()["access_count"] == 0
    uc = scopes.user_conn()
    assert uc.execute("SELECT access_count FROM memories WHERE id = ?",
                      (uid,)).fetchone()["access_count"] == 1
    uc.close()


def test_recall_hits_none_when_stores_hold_no_vectors(root, conn, monkeypatch):
    mem.add_memory(conn, "vectorless fact", embed=False, cfg=_CFG)
    monkeypatch.setattr(scopes, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    # embedding works, but nothing is embedded -> unavailable, not silence
    assert scopes.recall_hits(root, "q", cfg=_CFG, limit=3, min_score=0.5) is None


def test_recall_uses_short_network_timeout(root, conn, monkeypatch):
    """Recall rides every UserPromptSubmit hook: a hung API must not stall it
    with the default 30s HTTP timeout."""
    seen = {}

    def fake_post(url, payload, headers, timeout=None):
        seen["timeout"] = timeout
        return {"data": [{"embedding": [1.0, 0.0]}]}

    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(embed, "_http_post_json", fake_post)
    cfg = {"embedding": {"provider": "nvidia", "model": "m"}}
    scopes.recall_hits(root, "anything", cfg=cfg, limit=3, min_score=0.5)
    assert seen["timeout"] == 5
