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
    assert names == {"memory_search", "memory_add", "memory_context"}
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
