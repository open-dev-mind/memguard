"""MCP server: JSON-RPC handshake, tool listing, tool calls, error paths."""

from __future__ import annotations

from memguard import mcp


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
    assert names == {"memory_search", "memory_add", "memory_get", "memory_context",
                     "memory_supersede", "code_delegate", "models_list",
                     "handoff_get", "handoff_set",
                     "questions_list", "question_add", "question_close"}
    for t in resp["result"]["tools"]:
        assert t["inputSchema"]["type"] == "object"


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


def test_code_delegate_returns_attributed_draft(conn, monkeypatch):
    from memguard import llm

    monkeypatch.setattr(
        llm, "generate_code",
        lambda task, context=None, model=None, cfg=None: ("cheap-model", "def foo(): ..."))
    resp = _call(conn, "tools/call",
                 {"name": "code_delegate", "arguments": {"task": "write foo()"}})
    text = resp["result"]["content"][0]["text"]
    assert resp["result"]["isError"] is False
    assert "draft by cheap-model" in text
    assert "def foo(): ..." in text


def test_code_delegate_unavailable_is_not_an_error(conn, monkeypatch):
    """No key -> instruct the agent to write the code itself, keep isError False."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    resp = _call(conn, "tools/call",
                 {"name": "code_delegate", "arguments": {"task": "write foo()"}})
    assert resp["result"]["isError"] is False
    assert "unavailable" in resp["result"]["content"][0]["text"]


def test_code_delegate_passes_model_override(conn, monkeypatch):
    from memguard import llm

    seen = {}

    def fake_generate(task, context=None, model=None, cfg=None):
        seen["model"] = model
        return (model or "default", "ok")

    monkeypatch.setattr(llm, "generate_code", fake_generate)
    resp = _call(conn, "tools/call",
                 {"name": "code_delegate",
                  "arguments": {"task": "write foo()",
                                "model": "poolside/laguna-m.1:free"}})
    assert seen["model"] == "poolside/laguna-m.1:free"
    assert "draft by poolside/laguna-m.1:free" in resp["result"]["content"][0]["text"]


def test_models_list_renders_catalog(conn, monkeypatch):
    from memguard import llm

    monkeypatch.setattr(llm, "list_free_models",
                        lambda cfg, refresh=False: [
                            {"id": "a:free", "context": 100, "note": "coder"},
                            {"id": "b:free", "context": 200, "note": "reasoner"}])
    resp = _call(conn, "tools/call", {"name": "models_list", "arguments": {}})
    text = resp["result"]["content"][0]["text"]
    assert resp["result"]["isError"] is False
    assert "a:free" in text and "reasoner" in text and "code_delegate" in text


def test_models_list_unavailable_falls_back_to_default(conn, monkeypatch):
    from memguard import llm

    def boom(cfg, refresh=False):
        raise llm.LLMError("offline")

    monkeypatch.setattr(llm, "list_free_models", boom)
    resp = _call(conn, "tools/call", {"name": "models_list", "arguments": {}})
    assert resp["result"]["isError"] is False
    assert "default model" in resp["result"]["content"][0]["text"]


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
