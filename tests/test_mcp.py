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
    assert names == {"memory_search", "memory_add", "memory_context", "memory_supersede",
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
