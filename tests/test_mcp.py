"""MCP server: JSON-RPC handshake, tool listing, tool calls, error paths."""

from __future__ import annotations

from memguard import db, mcp


def _call(conn, method, params=None, msg_id=1):
    msg = {"jsonrpc": "2.0", "method": method}
    if msg_id is not None:
        msg["id"] = msg_id
    if params is not None:
        msg["params"] = params
    return mcp.handle_message(msg, conn)


def test_initialize_handshake(conn):
    resp = _call(conn, "initialize", {"protocolVersion": "2025-06-18"})
    result = resp["result"]
    assert result["serverInfo"]["name"] == "memguard"
    assert "tools" in result["capabilities"]
    assert "memory_add" in result["instructions"] or "memory" in result["instructions"]


def test_initialized_notification_no_reply(conn):
    assert _call(conn, "notifications/initialized", msg_id=None) is None


def test_tools_list(conn):
    resp = _call(conn, "tools/list")
    names = {t["name"] for t in resp["result"]["tools"]}
    assert names == {"memory_query", "memory_add", "consult", "handoff", "questions"}
    for t in resp["result"]["tools"]:
        assert t["inputSchema"]["type"] == "object"


def test_add_backfills_missing_vectors_only_when_the_provider_answered(root, conn, monkeypatch):
    calls = []
    monkeypatch.setattr(mcp.memory, "reembed",
                        lambda c, *, cfg, limit: calls.append(limit))
    add = {"name": "memory_add", "arguments": {"content": "stored without a provider"}}
    _call(conn, "tools/call", add)
    assert calls == []
    monkeypatch.setattr(mcp.memory, "add_memory", lambda *a, **k: (1, True))
    _call(conn, "tools/call", add)
    assert calls == [mcp._BACKFILL_PER_ADD]


def test_add_then_search_roundtrip(root, conn):
    add = _call(conn, "tools/call",
                {"name": "memory_add",
                 "arguments": {"content": "we deploy with docker compose",
                               "type": "convention"}})
    assert add["result"]["isError"] is False
    assert "Saved memory #" in add["result"]["content"][0]["text"]

    found = _call(conn, "tools/call",
                  {"name": "memory_search", "arguments": {"query": "docker deploy"}})
    assert "docker compose" in found["result"]["content"][0]["text"]


def test_search_no_hits_message(root, conn):
    resp = _call(conn, "tools/call",
                 {"name": "memory_search", "arguments": {"query": "nothing here"}})
    assert "No matching" in resp["result"]["content"][0]["text"]


def test_context_tool(root, conn):
    _call(conn, "tools/call",
          {"name": "memory_add", "arguments": {"content": "api rate limit is 100 rps"}})
    resp = _call(conn, "tools/call",
                 {"name": "memory_context", "arguments": {"budget": 300}})
    assert "rate limit" in resp["result"]["content"][0]["text"]


def test_consult_reports_statuses_and_paths(root, conn, monkeypatch):
    from memguard import llm

    seen = {}

    def fake_consult(question, *, cfg, out_dir, panel=None, context=None):
        seen.update(question=question, out_dir=out_dir, panel=panel, context=context)
        return [{"entry": "nvidia/a", "status": "ok",
                 "path": str(out_dir / "nvidia_a.md"), "seconds": 3},
                {"entry": "moonshot/kimi-k3", "status": "error",
                 "detail": "HTTP 429", "seconds": 1}]

    monkeypatch.setattr(llm, "consult", fake_consult)
    resp = _call(conn, "tools/call",
                 {"name": "consult",
                  "arguments": {"question": "which design?", "context": "the diff",
                                "panel": ["nvidia/a", "moonshot/kimi-k3"]}})
    text = resp["result"]["content"][0]["text"]
    assert resp["result"]["isError"] is False
    assert seen["question"] == "which design?" and seen["context"] == "the diff"
    assert seen["panel"] == ["nvidia/a", "moonshot/kimi-k3"]
    assert str(seen["out_dir"]).startswith(str(root / ".memguard" / "consults"))
    assert "1 answered" in text and "nvidia_a.md" in text and "HTTP 429" in text
    assert "synthesis is yours" in text


def test_consult_unavailable_is_not_an_error(root, conn, monkeypatch):
    """No panel/keys -> instruct the agent to proceed alone, keep isError False."""
    from memguard import llm

    monkeypatch.setattr(llm, "consult",
                        lambda *a, **k: (_ for _ in ()).throw(
                            llm.LLMError("no panel configured")))
    resp = _call(conn, "tools/call",
                 {"name": "consult", "arguments": {"question": "q"}})
    assert resp["result"]["isError"] is False
    assert "unavailable" in resp["result"]["content"][0]["text"]


def test_unknown_tool_is_tool_error_not_crash(conn):
    resp = _call(conn, "tools/call", {"name": "nope", "arguments": {}})
    assert resp["result"]["isError"] is True


def test_tool_exception_returned_as_error_result(root, conn):
    resp = _call(conn, "tools/call",
                 {"name": "memory_add", "arguments": {"content": "   "}})
    assert resp["result"]["isError"] is True
    assert "memguard error" in resp["result"]["content"][0]["text"]


def test_unknown_method_error(conn):
    resp = _call(conn, "resources/list")
    assert resp["error"]["code"] == -32601


def test_ping(conn):
    assert _call(conn, "ping")["result"] == {}


def test_id_zero_is_answered(conn):
    resp = _call(conn, "tools/list", msg_id=0)
    assert resp is not None and resp["id"] == 0


# --- lazy root resolution (conn=None, as the live server runs) ---

def test_project_dir_arg_targets_explicit_project(root, monkeypatch):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    add = _call(None, "tools/call",
                {"name": "memory_add",
                 "arguments": {"content": "explicit project dir works",
                               "project_dir": str(root)}})
    assert add["result"]["isError"] is False
    found = _call(None, "tools/call",
                  {"name": "memory_search",
                   "arguments": {"query": "explicit project", "project_dir": str(root)}})
    assert "explicit project dir works" in found["result"]["content"][0]["text"]


def test_no_root_is_actionable_error_and_creates_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    resp = _call(None, "tools/call",
                 {"name": "memory_search", "arguments": {"query": "anything"}})
    assert resp["result"]["isError"] is True
    assert "memguard init" in resp["result"]["content"][0]["text"]
    assert not (tmp_path / ".memguard").exists()


def test_project_dir_without_memguard_dir_is_error(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    resp = _call(None, "tools/call",
                 {"name": "memory_add",
                  "arguments": {"content": "x", "project_dir": str(tmp_path)}})
    assert resp["result"]["isError"] is True
    assert "memguard init" in resp["result"]["content"][0]["text"]
    assert not (tmp_path / ".memguard").exists()


def test_tools_expose_project_dir_param(conn):
    resp = _call(conn, "tools/list")
    for t in resp["result"]["tools"]:
        assert "project_dir" in t["inputSchema"]["properties"]


def test_memory_get_returns_full_text_and_touches(root, conn):
    long = "the full decision text " + "detail " * 60
    _call(conn, "tools/call", {"name": "memory_add", "arguments": {"content": long}})
    resp = _call(conn, "tools/call", {"name": "memory_get", "arguments": {"id": 1}})
    text = resp["result"]["content"][0]["text"]
    assert resp["result"]["isError"] is False
    assert long.strip() in text and "#1" in text
    assert conn.execute("SELECT access_count FROM memories WHERE id = 1"
                        ).fetchone()["access_count"] == 1


def test_memory_get_missing_id_is_error(root, conn):
    resp = _call(conn, "tools/call", {"name": "memory_get", "arguments": {"id": 42}})
    assert resp["result"]["isError"] is True
    assert "No memory #42" in resp["result"]["content"][0]["text"]


def test_memory_get_flags_superseded(root, conn):
    _call(conn, "tools/call", {"name": "memory_add", "arguments": {"content": "old rule"}})
    _call(conn, "tools/call", {"name": "memory_add",
                               "arguments": {"content": "new rule", "supersedes": 1}})
    resp = _call(conn, "tools/call", {"name": "memory_get", "arguments": {"id": 1}})
    assert "SUPERSEDED by #2" in resp["result"]["content"][0]["text"]


def test_memory_get_user_scope_without_store_is_error(root, conn):
    resp = _call(conn, "tools/call",
                 {"name": "memory_get", "arguments": {"id": 1, "scope": "user"}})
    assert resp["result"]["isError"] is True
    assert "No user memory store" in resp["result"]["content"][0]["text"]


def test_memory_add_noop_reports_existing_id(root, conn, monkeypatch):
    from memguard import memory as mem_mod
    monkeypatch.setattr(mem_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    cfg = {"embedding": {"provider": "local"}}
    mcp._dispatch_tool("memory_add", {"content": "fact one"}, conn, cfg=cfg)
    resp = mcp._dispatch_tool("memory_add", {"content": "fact one again"}, conn, cfg=cfg)
    text = resp["content"][0]["text"]
    assert "Not saved" in text and "#1" in text and "supersedes=1" in text
    assert conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 1


def test_memory_add_warns_a_long_entry_cannot_be_superseded_piecemeal(root, conn,
                                                                      monkeypatch):
    from memguard import memory as mem_mod
    monkeypatch.setattr(mem_mod, "embed_texts",
                        lambda texts, **kw: [[1.0, 0.0]] * len(texts))
    cfg = {"embedding": {"provider": "local"}}
    long_content = "decyzja architektoniczna " + "szczegol " * 400
    resp = mcp._dispatch_tool("memory_add", {"content": long_content}, conn, cfg=cfg)
    text = resp["content"][0]["text"]
    assert "Saved memory #" in text
    assert "passages" in text and "supersedes" in text


def test_serve_roundtrips_utf8_despite_legacy_locale_stdio(tmp_path):
    """Windows decodes stdio in the console codepage (cp1250 on Polish
    systems) unless serve forces UTF-8 — Polish payloads were stored mangled
    ("testów" -> "testĂłw"). PYTHONIOENCODING simulates that locale on any OS."""
    import json
    import os
    import subprocess
    import sys

    (tmp_path / ".memguard").mkdir()
    env = {**os.environ, "PYTHONIOENCODING": "cp1250",
           "MEMGUARD_HOME": str(tmp_path / "mg-home")}
    env.pop("NVIDIA_API_KEY", None)  # provider must resolve to none — no network
    content = "decyzja: obsługujemy wyłącznie żółte encje (ąćęłńóśźż)"
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "memory_add", "arguments": {"content": content}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "memory_get", "arguments": {"id": 1}}},
    ]
    payload = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in msgs)
    proc = subprocess.run([sys.executable, "-m", "memguard", "serve"],
                          input=payload.encode("utf-8"), capture_output=True,
                          cwd=tmp_path, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    replies = [json.loads(ln) for ln in proc.stdout.decode("utf-8").splitlines()
               if ln.strip()]
    saved = next(r for r in replies if r.get("id") == 2)
    assert "Saved memory #1" in saved["result"]["content"][0]["text"]
    got = next(r for r in replies if r.get("id") == 3)
    assert content in got["result"]["content"][0]["text"]


def test_memory_add_accepts_anchor_and_declares_it(root, conn):
    """The handler always read `anchor`; without it in the schema no MCP
    client could ever know to send one - which is why almost none did."""
    props = next(t for t in _call(conn, "tools/list")["result"]["tools"]
                 if t["name"] == "memory_add")["inputSchema"]["properties"]
    assert "anchor" in props

    _call(conn, "tools/call",
          {"name": "memory_add",
           "arguments": {"content": "the pool must stay at size 1 here",
                         "anchor": "src/db.py"}})
    row = db.connect(root / db.DIR_NAME / db.DB_NAME).execute(
        "SELECT anchor FROM memories ORDER BY id DESC LIMIT 1").fetchone()
    assert row["anchor"] == "src/db.py"


def test_failure_type_needs_intent_and_says_why(root, conn):
    resp = _call(conn, "tools/call",
                 {"name": "memory_add",
                  "arguments": {"content": "mock-fs breaks in the CI container",
                                "type": "failure"}})
    assert resp["result"]["isError"] is True
    assert "intent" in resp["result"]["content"][0]["text"]


def test_failure_roundtrip_is_found_by_the_goal(root, conn):
    _call(conn, "tools/call",
          {"name": "memory_add",
           "arguments": {"content": "mock-fs rozjezdza sie z overlayfs",
                         "type": "failure",
                         "intent": "how to mock the filesystem in tests"}})
    found = _call(conn, "tools/call",
                  {"name": "memory_query",
                   "arguments": {"query": "how to mock the filesystem"}})
    text = found["result"]["content"][0]["text"]
    assert "[failure]" in text and "how to mock the filesystem in tests ->" in text


def test_initialize_stamps_the_server_version(root, conn):
    from memguard import __version__
    _call(conn, "initialize", {"protocolVersion": "2025-06-18",
                               "clientInfo": {"name": "claude-code"}})
    row = conn.execute("SELECT client, version FROM hook_heartbeat "
                       "WHERE event = 'mcp'").fetchone()
    assert row["version"] == __version__ and row["client"] == "claude-code"
