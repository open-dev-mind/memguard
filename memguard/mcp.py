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

from memguard import __version__, db, llm, memory, scopes, worklog
from memguard.config import load_config, load_dotenv

PROTOCOL_VERSION = "2025-06-18"

# Set at `initialize` from the client's declared name; stored as a memory's
# provenance (source_tool) so you can tell which CLI wrote a fact.
_CLIENT_NAME: Optional[str] = None

_PROJECT_DIR_PROP = {
    "type": "string",
    "description": (
        "Absolute path to the project root (the directory containing .memguard). "
        "Only needed when the server was not started inside the project, e.g. a "
        "globally registered server."
    ),
}

_READ_SCOPE_PROP = {
    "type": "string", "enum": ["both", "project", "user"], "default": "both",
    "description": ("Which store to read: 'project' (this repo), 'user' (your ~/.memguard, "
                    "shared across all projects), or 'both' (default)."),
}

_WRITE_SCOPE_PROP = {
    "type": "string", "enum": ["project", "user"], "default": "project",
    "description": ("Where to store it: 'project' (this repo, shared with the team) or "
                    "'user' (~/.memguard — your own convention/preference across all projects)."),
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
                "scope": _READ_SCOPE_PROP,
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
                "supersedes": {
                    "type": "integer",
                    "description": ("Id of a memory this one replaces; the old one drops out of "
                                    "recall. Use it when a decision changes rather than piling "
                                    "up contradictory memories."),
                },
                "anchor": {
                    "type": "string",
                    "description": ("Optional: tie this memory to code so it can be flagged when "
                                    "orphaned — a glob ('src/auth/*.py') or 'grep:PATTERN'."),
                },
                "scope": _WRITE_SCOPE_PROP,
                "project_dir": _PROJECT_DIR_PROP,
            },
            "required": ["content"],
        },
    },
    {
        "name": "memory_get",
        "description": (
            "Fetch one memory's full text and metadata by id. Use it when automatic "
            "recall shows a truncated pointer like '-> memory_get(12)', or when you "
            "need the exact wording of a memory found earlier."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "The memory id (e.g. from #12)."},
                "scope": {
                    "type": "string", "enum": ["project", "user"], "default": "project",
                    "description": "Which store the id lives in (ids are per-store).",
                },
                "project_dir": _PROJECT_DIR_PROP,
            },
            "required": ["id"],
        },
    },
    {
        "name": "memory_supersede",
        "description": (
            "Mark that memory #new_id replaces #old_id, so the outdated one drops out of "
            "recall while staying in history. Use it when a prior decision changes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "new_id": {"type": "integer", "description": "The memory that stays."},
                "old_id": {"type": "integer", "description": "The memory it replaces."},
                "scope": _WRITE_SCOPE_PROP,
                "project_dir": _PROJECT_DIR_PROP,
            },
            "required": ["new_id", "old_id"],
        },
    },
    {
        "name": "memory_context",
        "description": (
            "Get a token-budgeted block of the most relevant project memories "
            "(optionally focused by a query). Links written as [[#12]] pull that memory "
            "in as a neighbour. Use when you need broad context cheaply."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "budget": {"type": "integer", "default": 1500, "minimum": 100},
                "scope": _READ_SCOPE_PROP,
                "project_dir": _PROJECT_DIR_PROP,
            },
        },
    },
    {
        "name": "code_delegate",
        "description": (
            "Draft code with the project's configured cheap model instead of writing it "
            "yourself. Division of labor: YOU plan, decide, review and test; the cheap "
            "model types the code. Use it for any non-trivial code writing. Give a "
            "self-contained task (goal, target files, interfaces, constraints) and paste "
            "the relevant existing code into `context` — the model sees nothing else. "
            "ALWAYS review the returned draft before applying it; you own the result."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": ("Self-contained spec of the code to write: goal, "
                                    "expected interface, constraints, style notes."),
                },
                "context": {
                    "type": "string",
                    "description": ("Relevant existing code/docs pasted verbatim "
                                    "(signatures to match, surrounding code, examples)."),
                },
                "model": {
                    "type": "string",
                    "description": ("Exact model id to use instead of the configured "
                                    "default — pick it per task from `models_list` "
                                    "(coding model for code, stronger reasoning model "
                                    "for review/test drafts)."),
                },
                "project_dir": _PROJECT_DIR_PROP,
            },
            "required": ["task"],
        },
    },
    {
        "name": "models_list",
        "description": (
            "List the free models available for delegation (OpenRouter ':free' catalog + "
            "NVIDIA NIM endpoints), each with id, provider and purpose. Check it once per "
            "session before using `code_delegate`, then pick the model per task via its "
            "`model` argument: a coding model to write code, a stronger reasoning model "
            "to review or draft tests. Cached ~24h."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {"type": "boolean", "default": False,
                            "description": "Bypass the cache and re-fetch the catalog."},
                "project_dir": _PROJECT_DIR_PROP,
            },
        },
    },
    {
        "name": "handoff_get",
        "description": (
            "Read this project's work handoff (goal / progress / next step) left by the "
            "previous session. Check it at the start of a task to continue instead of restarting."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"project_dir": _PROJECT_DIR_PROP},
        },
    },
    {
        "name": "handoff_set",
        "description": (
            "Update the work handoff so the next session (or another AI tool) picks up where "
            "you left off. Call it before finishing a task or before context runs out. Any "
            "omitted field keeps its previous value — set just `next_step` for a quick update."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "What we are trying to achieve."},
                "progress": {"type": "string", "description": "Where things stand now."},
                "next_step": {"type": "string", "description": "The next concrete step."},
                "project_dir": _PROJECT_DIR_PROP,
            },
        },
    },
    {
        "name": "questions_list",
        "description": (
            "List this project's OPEN questions — conflicts or concerns raised earlier that "
            "are not yet decided. Review them in every status report; they do not disappear "
            "on their own."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"project_dir": _PROJECT_DIR_PROP},
        },
    },
    {
        "name": "question_add",
        "description": (
            "Record an open question — an unresolved decision, a concern, a conflict between "
            "instructions and reality. It stays surfaced every session until closed explicitly, "
            "so it cannot be silently dropped."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The unresolved question."},
                "project_dir": _PROJECT_DIR_PROP,
            },
            "required": ["question"],
        },
    },
    {
        "name": "question_close",
        "description": (
            "Close an open question by its id once it has been decided or resolved."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "The question id from questions_list."},
                "project_dir": _PROJECT_DIR_PROP,
            },
            "required": ["id"],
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


def _tag(rows, scope: str) -> list[dict]:
    out = []
    for r in rows:
        d = dict(r)
        d["scope"] = scope
        out.append(d)
    return out


def _with_user(fn):
    """Run *fn* against the global ~/.memguard store; None when it doesn't exist."""
    uc = scopes.user_conn()
    if uc is None:
        return None
    try:
        return fn(uc)
    finally:
        uc.close()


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
        scope = args.get("scope", "both")
        limit = int(args.get("limit", 5))
        rows: list[dict] = []
        if scope in ("project", "both"):
            rows += _tag(memory.search(conn, args["query"], limit=limit,
                                       mtype=args.get("type"), cfg=cfg), "project")
        if scope in ("user", "both"):
            urows = _with_user(lambda uc: _tag(
                memory.search(uc, args["query"], limit=limit,
                              mtype=args.get("type"), cfg=cfg), "user"))
            if urows:
                rows += urows
        if not rows:
            return _text_result("No matching memories.")
        lines = []
        for r in rows:
            tag = "" if r["scope"] == "project" else "[user] "
            lines.append(f"- {tag}[{r['type']}] (#{r['id']}) " + " ".join(r["content"].split()))
        return _text_result("\n".join(lines))
    if name == "memory_add":
        scope = args.get("scope", "project")
        target, close = (scopes.user_conn(create=True), True) if scope == "user" else (conn, False)
        warns: list[str] = []
        near: list[tuple] = []
        noop: list[tuple] = []
        try:
            rowid, embedded = memory.add_memory(
                target, args["content"], args.get("type", "decision"),
                tags=args.get("tags"), cfg=cfg, warn=warns.append,
                source_tool=_CLIENT_NAME or "mcp",
                supersedes=args.get("supersedes"), anchor=args.get("anchor"),
                on_near=lambda row, score: near.append((row, score)),
                on_noop=lambda row, score: noop.append((row, score)))
        finally:
            if close:
                target.close()
        if noop:
            row, score = noop[0]
            return _text_result(
                f"Not saved: {int(score * 100)}% identical to existing memory "
                f"#{row['id']} — this fact is already stored. If it genuinely "
                f"changed, save the new version with supersedes={row['id']}.")
        where = " in user memory" if scope == "user" else ""
        note = " (FTS only)" if not embedded else ""
        suffix = f" [{'; '.join(warns)}]" if warns else ""
        hint = ""
        if near:
            row, score = near[0]
            hint = (f" Note: {int(score * 100)}% similar to #{row['id']}; if this replaces it, "
                    f"call memory_supersede(new_id={rowid}, old_id={row['id']}, scope={scope}).")
        return _text_result(f"Saved memory #{rowid}{where}{note}.{suffix}{hint}")
    if name == "memory_get":
        scope = args.get("scope", "project")
        target, close = (scopes.user_conn(), True) if scope == "user" else (conn, False)
        if target is None:
            return _text_result("No user memory store yet.", is_error=True)
        try:
            row = memory.get_memory(target, int(args["id"]))
            if row is None:
                return _text_result(f"No memory #{args['id']} in the {scope} store.",
                                    is_error=True)
            memory.touch(target, [row["id"]])
            newer = memory.superseded_by(target, row["id"])
        finally:
            if close:
                target.close()
        parts = [f"#{row['id']} [{row['type']}] (added {row['created_at']}"
                 + (f", by {row['source_tool']}" if row["source_tool"] else "") + ")"]
        if newer is not None:
            parts.append(f"SUPERSEDED by #{newer} — fetch that one; this is history.")
        parts.append(row["content"])
        if row["tags"]:
            parts.append(f"tags: {row['tags']}")
        if row["anchor"]:
            parts.append(f"anchor: {row['anchor']}")
        return _text_result("\n".join(parts))
    if name == "memory_supersede":
        scope = args.get("scope", "project")
        target, close = (scopes.user_conn(), True) if scope == "user" else (conn, False)
        if target is None:
            return _text_result("No user memory store yet.", is_error=True)
        try:
            memory.mark_supersedes(target, int(args["new_id"]), int(args["old_id"]))
        finally:
            if close:
                target.close()
        return _text_result(f"#{args['new_id']} now supersedes #{args['old_id']} "
                            "(the old memory drops out of recall).")
    if name == "memory_context":
        scope = args.get("scope", "both")
        budget = int(args.get("budget", 1500))
        blocks: list[str] = []
        if scope in ("project", "both"):
            b = memory.build_context(conn, budget=budget, query=args.get("query"),
                                     cfg=cfg, header="# Project memory")
            if b:
                blocks.append(b)
        if scope in ("user", "both"):
            b = _with_user(lambda uc: memory.build_context(
                uc, budget=budget, query=args.get("query"), cfg=cfg, header="# User memory"))
            if b:
                blocks.append(b)
        return _text_result("\n\n".join(blocks) or "Memory is empty.")
    if name == "code_delegate":
        try:
            model, text = llm.generate_code(args["task"], context=args.get("context"),
                                            model=args.get("model"), cfg=cfg)
        except llm.LLMError as exc:
            # Not isError: delegation degrades to normal work, it never blocks it.
            return _text_result(f"Code delegation unavailable ({exc}). Write this "
                                "code yourself and mention delegation was skipped.")
        return _text_result(f"[draft by {model} — review before applying]\n\n{text}")
    if name == "models_list":
        try:
            models = llm.list_models(cfg, refresh=bool(args.get("refresh")))
        except llm.LLMError as exc:
            return _text_result(f"Model catalog unavailable ({exc}) — use the "
                                "configured default model.")
        if not models:
            return _text_result("No free models in the catalog right now — use the "
                                "configured default model.")
        lines = [f"- {m['id']} [{m.get('provider', 'openrouter')}]"
                 f" (ctx {m['context'] or '?'}): {m['note']}" for m in models]
        return _text_result(
            "Free models (openrouter = ':free' catalog, nvidia = NIM endpoint) — "
            "pick per task, pass as `model` to code_delegate:\n" + "\n".join(lines))
    if name == "handoff_get":
        row = worklog.get_handoff(conn)
        if row is None:
            return _text_result("No handoff set.")
        parts = [f"Handoff (updated {row['updated_at']}):"]
        for label, key in (("Goal", "goal"), ("Progress", "progress"), ("Next", "next_step")):
            if row[key]:
                parts.append(f"  {label}: {' '.join(row[key].split())}")
        return _text_result("\n".join(parts))
    if name == "handoff_set":
        if not any(args.get(k) for k in ("goal", "progress", "next_step")):
            return _text_result("Provide at least one of goal / progress / next_step.",
                                is_error=True)
        worklog.set_handoff(conn, goal=args.get("goal"), progress=args.get("progress"),
                            next_step=args.get("next_step"))
        return _text_result("Handoff updated.")
    if name == "questions_list":
        rows = worklog.list_questions(conn)
        if not rows:
            return _text_result("No open questions.")
        return _text_result("\n".join(
            f"- #{r['id']} " + " ".join(r["question"].split()) for r in rows))
    if name == "question_add":
        qid = worklog.add_question(conn, args["question"])
        return _text_result(f"Opened question #{qid}.")
    if name == "question_close":
        ok = worklog.close_question(conn, int(args["id"]))
        return _text_result(f"Closed question #{args['id']}." if ok
                            else f"No open question #{args['id']}.", is_error=not ok)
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
        params = msg.get("params") or {}
        global _CLIENT_NAME  # noqa: PLW0603 - server-wide provenance, set once at handshake
        _CLIENT_NAME = (params.get("clientInfo") or {}).get("name") or None
        client_ver = params.get("protocolVersion") or PROTOCOL_VERSION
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
