"""Hook dispatcher: one entry point for every CLI hook event.

`memguard hook <event>` reads the hook payload (JSON) from stdin and returns:
  exit 0 — allow; stdout may inject context (SessionStart / UserPromptSubmit)
  exit 2 — block; stderr explains why (PreToolUse denies the call, Stop keeps
           the agent working)

Design rules:
  * fail-open — an internal error must never brick the user's session;
  * fast + model-free — recall is local FTS, no network, no tokens burned
    deciding what to remember;
  * silent when there is nothing to say — no noise in every prompt.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from memguard import db, memory, report, rules, verify, worklog
from memguard.config import load_config
from memguard.tokens import count_tokens

EVENTS = ("pre-tool-use", "post-tool-use", "stop", "session-start", "user-prompt-submit")


def _root_for(payload: dict) -> Optional[Path]:
    cwd = payload.get("cwd")
    return db.find_root(Path(cwd) if cwd else None)


def _connect(root: Optional[Path]):
    if root is None:
        raise FileNotFoundError("no .memguard directory")
    return db.connect(root / db.DIR_NAME / db.DB_NAME, create=False)


def _record_rule_fires(root: Optional[Path], reasons: list[str], kind: str) -> None:
    """Log each fired rule for `memguard report`; never let it break the hook."""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return
    try:
        for reason in reasons:
            rid = rules.rule_id_of(reason)
            if rid:
                report.record_rule_event(conn, rid, kind)
    except Exception:  # noqa: BLE001 - reporting must not affect enforcement
        pass
    finally:
        conn.close()


def session_index(root: Optional[Path], payload: dict) -> str:
    """Micro-index injected at session start: counts + top hooks, ~250 tokens.

    Deliberately NOT the whole memory — the agent pulls details on demand via
    the `memory_search` MCP tool. That is the token economy.
    """
    cfg = load_config(root)
    if not cfg["session_start"].get("enabled", True):
        return ""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return ""
    try:
        st = memory.stats(conn)
        if not st["total"]:
            return ""
        budget = int(cfg["session_start"].get("budget_tokens", 250))
        top = int(cfg["session_start"].get("top", 5))
        types = ", ".join(f"{k}: {v}" for k, v in st["by_type"].items())
        lines = [
            f"<memguard>This project has {st['total']} persistent memories ({types}).",
            "Search them with the `memory_search` MCP tool (or `memguard search`) "
            "before assuming; save new decisions with `memory_add`. Recent/most used:",
        ]
        used = sum(count_tokens(ln) for ln in lines)
        rows = conn.execute(
            "SELECT type, content FROM memories "
            "ORDER BY access_count DESC, created_at DESC LIMIT ?", (top,))
        for r in rows.fetchall():
            snippet = " ".join(r["content"].split())
            if len(snippet) > 120:
                snippet = snippet[:119] + "…"
            line = f"- [{r['type']}] {snippet}"
            t = count_tokens(line)
            if used + t > budget:
                break
            lines.append(line)
            used += t
        lines.append("</memguard>")
        return "\n".join(lines)
    finally:
        conn.close()


def worklog_index(root: Optional[Path], payload: dict) -> str:
    """Handoff + open questions injected at session start (before the memory
    micro-index): the actionable work state the last session left behind."""
    cfg = load_config(root)
    if not cfg["session_start"].get("enabled", True):
        return ""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return ""
    try:
        return worklog.render_block(
            conn, budget=int(cfg["session_start"].get("budget_tokens", 250)))
    finally:
        conn.close()


def recall_block(root: Optional[Path], payload: dict) -> str:
    """Automatic per-prompt recall: the user's prompt is the search query.

    Local FTS only — zero model calls, zero cost, silent on no hits. This is
    how memory reaches the agent without the developer asking for it.
    """
    cfg = load_config(root)
    rc = cfg["recall"]
    if not rc.get("enabled", True):
        return ""
    prompt = (payload.get("prompt") or "").strip()
    if len(prompt) < int(rc.get("min_prompt_chars", 12)) or prompt.startswith("/"):
        return ""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return ""
    try:
        rows = memory.search(conn, prompt, mode="fts", limit=int(rc.get("limit", 3)),
                             cfg=cfg, touch_hits=True, match_any=True)
        if not rows:
            return ""
        budget = int(rc.get("budget_tokens", 500))
        lines = ["<memguard-recall>Possibly relevant project memory:"]
        used = count_tokens(lines[0])
        kept = 0
        for r in rows:
            line = f"- [{r['type']}] " + " ".join(r["content"].split())
            t = count_tokens(line)
            if used + t > budget:
                break
            lines.append(line)
            used += t
            kept += 1
        if not kept:
            return ""
        lines.append("</memguard-recall>")
        return "\n".join(lines)
    finally:
        conn.close()


def handle_hook(event: str, payload: dict) -> tuple[int, str, str]:
    """Pure dispatcher: returns (exit_code, stdout, stderr). Fail-open."""
    try:
        root = _root_for(payload)
        if event == "pre-tool-use":
            reason = rules.check_pre_tool_use(rules.load_rules(root), payload)
            if reason:
                _record_rule_fires(root, [reason], "block")
                return (2, "", f"MemGuard blocked this: {reason}")
            return (0, "", "")
        if event == "post-tool-use":
            notes = rules.run_post_tool_use(rules.load_rules(root), payload)
            if notes:
                _record_rule_fires(root, notes, "after_edit")
            return (0, "", "\n".join(notes))
        if event == "stop":
            reason = rules.check_stop(rules.load_rules(root), payload)
            if reason:
                _record_rule_fires(root, [reason], "before_stop")
                return (2, "", f"MemGuard: {reason}")
            note = verify.verify_claims(payload, load_config(root))
            return (2, "", f"MemGuard: {note}") if note else (0, "", "")
        if event == "session-start":
            parts = [worklog_index(root, payload), session_index(root, payload)]
            return (0, "\n".join(p for p in parts if p), "")
        if event == "user-prompt-submit":
            return (0, recall_block(root, payload), "")
        return (0, "", f"[memguard] unknown hook event '{event}'")
    except Exception as exc:  # noqa: BLE0001 - a hook must never brick the session
        return (0, "", f"[memguard] hook error (fail-open): {exc}")
