"""MCP server (stdio): the cross-CLI door into project memory.

Any MCP-capable agent (Claude Code, Gemini CLI / Antigravity, Codex, …) gets
three tools: memory_search, memory_add, memory_context. The tool descriptions
double as standing instructions — this is what makes agents save and recall
memory autonomously, without the developer asking.

Protocol: JSON-RPC 2.0, one JSON object per line over stdin/stdout. Only the
tools capability is implemented — deliberately; a small server is a reliable
server. No SDK dependency.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

from memguard import __version__, db, memory
from memguard.config import load_config, load_dotenv

PROTOCOL_VERSION = "2025-06-18"

_PROJECT_DIR_PROP = {
    "type": "string",
    "description": (
        "Absolute path to the project root (the directory containing .memguard). "
        "Only needed when the server was not started inside the project, e.g. a "
        "globally registered server."
    ),
}

TOOLS = [
    {
        "name": "memory_search",
        "description": (
            "Search this project's persistent memory (architecture decisions, conventions, "
            "bugfixes, patterns). Use it BEFORE assuming anything about prior decisions or "
            "when the user refers to earlier work."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for."},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 25},
                "type": {"type": "string", "enum": memory.MEMORY_TYPES,
                         "description": "Optional filter by memory type."},
                "project_dir": _PROJECT_DIR_PROP,
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_add",
        "description": (
            "Save a durable project memory. Call this whenever an architectural decision, "
            "convention, non-obvious fix or user preference is established — one concise "
            "fact per call. It persists across sessions and across AI tools."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "The fact to remember."},
                "type": {"type": "string", "enum": memory.MEMORY_TYPES, "default": "decision"},
                "tags": {"type": "string", "description": "Optional comma-separated tags."},
                "project_dir": _PROJECT_DIR_PROP,
            },
            "required": ["content"],
        },
    },
    {
        "name": "memory_context",
        "description": (
            "Get a token-budgeted block of the most relevant project memories "
            "(optionally focused by a query). Use when you need broad context cheaply."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "budget": {"type": "integer", "default": 1500, "minimum": 100},
                "project_dir": _PROJECT_DIR_PROP,
            },
        },
    },
]

_INSTRUCTIONS = (
    "memguard is this project's persistent memory. Search before assuming "
    "(memory_search); save every durable decision/convention as you make it "
    "(memory_add). Memories are shared by all AI tools working on this project."
)


def _text_result(text: str, *, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _resolve_root(args: dict) -> Path:
    """Project root for this call: explicit `project_dir` beats cwd walk-up.

    Raises FileNotFoundError with an actionable message — never silently
    creates `.memguard/` somewhere the user did not intend (a globally
    registered server may run with an arbitrary cwd).
    """
    project_dir = args.get("project_dir")
    if project_dir:
        root = Path(project_dir).expanduser().resolve()
        if not (root / db.DIR_NAME).is_dir():
            raise FileNotFoundError(
                f"no {db.DIR_NAME}/ in {root} — run `memguard init` there first")
        return root
    root = db.find_root()
    if root is None:
        raise FileNotFoundError(
            f"no {db.DIR_NAME}/ found walking up from {Path.cwd()} — run "
            "`memguard init` in the project root, or pass project_dir")
    return root


def _call_tool(name: str, args: dict, conn=None) -> dict:
    """Run one tool call. When *conn* is None the project is resolved lazily
    from `project_dir` / cwd and the connection is closed afterwards."""
    owned = conn is None
    if owned:
        root = _resolve_root(args)
        conn = db.connect(root / db.DIR_NAME / db.DB_NAME)
        cfg = load_config(root)
    else:
        cfg = load_config()
    try:
        return _dispatch_tool(name, args, conn, cfg)
    finally:
        if owned:
            conn.close()


def _dispatch_tool(name: str, args: dict, conn, cfg: dict) -> dict:
    if name == "memory_search":
        rows = memory.search(conn, args["query"], limit=int(args.get("limit", 5)),
                             mtype=args.get("type"), cfg=cfg)
        if not rows:
            return _text_result("No matching memories.")
        lines = [f"- [{r['type']}] (#{r['id']}) " + " ".join(r["content"].split())
                 for r in rows]
        return _text_result("\n".join(lines))
    if name == "memory_add":
        warns: list[str] = []
        rowid, embedded = memory.add_memory(
            conn, args["content"], args.get("type", "decision"),
            tags=args.get("tags"), cfg=cfg, warn=warns.append)
        note = " (FTS only)" if not embedded else ""
        suffix = f" [{'; '.join(warns)}]" if warns else ""
        return _text_result(f"Saved memory #{rowid}{note}.{suffix}")
    if name == "memory_context":
        block = memory.build_context(conn, budget=int(args.get("budget", 1500)),
                                     query=args.get("query"), cfg=cfg)
        return _text_result(block or "Memory is empty.")
    return _text_result(f"Unknown tool '{name}'.", is_error=True)


def handle_message(msg: dict, conn=None) -> Optional[dict]:
    """Handle one JSON-RPC message; None for notifications (no reply).

    *conn* is optional: tests inject one; the live server passes None so each
    tool call resolves its project (and DB) lazily.
    """
    method = msg.get("method", "")
    has_id = "id" in msg
    msg_id = msg.get("id")

    def ok(result: dict) -> Optional[dict]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result} if has_id else None

    def err(code: int, message: str) -> Optional[dict]:
        return ({"jsonrpc": "2.0", "id": msg_id,
                 "error": {"code": code, "message": message}} if has_id else None)

    if method == "initialize":
        client_ver = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION
        return ok({
            "protocolVersion": client_ver,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "memguard", "version": __version__},
            "instructions": _INSTRUCTIONS,
        })
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        try:
            return ok(_call_tool(name, args, conn))
        except Exception as exc:  # noqa: BLE0001 - surface as tool error, keep serving
            return ok(_text_result(f"memguard error: {exc}", is_error=True))
    return err(-32601, f"method not found: {method}")


def serve() -> None:  # pragma: no cover - thin IO loop over handle_message
    """Run the stdio server until stdin closes.

    No DB is opened up front: a globally registered server may start with an
    arbitrary cwd, and connecting eagerly would plant a stray .memguard DB
    there. Each tool call resolves the project on its own.
    """
    load_dotenv()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
