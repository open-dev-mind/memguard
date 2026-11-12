"""`memguard report` — is the memory earning its keep?

Three questions the report answers, from data the system already accrues:
  * what is stored (by type, by which tool wrote it, how much is dead weight);
  * what actually gets recalled (access counts) vs never-read entries;
  * which rules fire (logged on each firing) vs sit disabled.

All read-only aggregation; the only write in this module is record_rule_event,
called from the hooks when a rule actually fires.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from memguard import rules as rules_mod
from memguard import verify as verify_mod
from memguard.config import load_config
from memguard.memory import _ACTIVE  # one definition of "active" for the whole codebase


def record_rule_event(conn: sqlite3.Connection, rule_id: str, kind: str) -> None:
    """Log one rule firing (block / after_edit / before_stop). Best-effort."""
    conn.execute("INSERT INTO rule_events (rule_id, kind) VALUES (?, ?)", (rule_id, kind))
    conn.commit()


# Where the interesting part of a tool call lives, per tool input key. Shell
# commands and edited paths are what a later "what did it actually do?" asks
# about; anything else is logged by tool name alone.
_TARGET_KEYS = ("command", "file_path", "notebook_path", "path")


def action_target(tool_input: dict, limit: int) -> Optional[str]:
    """The one field worth keeping from a tool call, truncated to *limit*."""
    for key in _TARGET_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val:
            flat = " ".join(val.split())
            return flat[:limit] if limit > 0 else flat
    return None


def record_action(conn: sqlite3.Connection, tool: str, decision: str, *,
                  rule_id: Optional[str] = None, target: Optional[str] = None) -> None:
    """Log one guarded tool call — allowed ones too, which is the whole point."""
    conn.execute(
        "INSERT INTO action_log (tool, decision, rule_id, target) VALUES (?, ?, ?, ?)",
        (tool, decision, rule_id, target))
    conn.commit()


_STREAK_WINDOW = "-10 minutes"


def consecutive_blocks(conn: sqlite3.Connection, tool: str,
                       target: Optional[str], limit: int = 10) -> int:
    """How many times in a row this (tool, target) was blocked recently.

    Only rows for the same pair count or reset the streak: action_log is shared
    by every session on the project and an agent rarely retries back-to-back, so
    an unrelated call in between (its own `git status`, another agent's edit)
    must not hide a retry loop. The time window keeps yesterday's blocks out."""
    rows = conn.execute(
        "SELECT decision FROM action_log WHERE tool = ? AND target IS ? "
        "AND created_at >= datetime('now', ?) ORDER BY id DESC LIMIT ?",
        (tool, target, _STREAK_WINDOW, limit)).fetchall()
    streak = 0
    for r in rows:
        if r["decision"] != "block":
            break
        streak += 1
    return streak


def prune_actions(conn: sqlite3.Connection, days: int) -> int:
    """Drop action_log rows older than *days* (0 keeps everything)."""
    # Doctor's latency probe (`input=b"{}"`) used to log `tool = '?'` on every run.
    conn.execute("DELETE FROM action_log WHERE tool = '?'")
    if days <= 0:
        conn.commit()
        return 0
    cur = conn.execute(
        "DELETE FROM action_log WHERE created_at < datetime('now', ?)", (f"-{days} days",))
    conn.commit()
    return cur.rowcount or 0


def _scalar(conn, sql, params=()):
    row = conn.execute(sql, params).fetchone()
    return row[0] if row else 0


def _memory_section(conn, label: str = "Memory") -> list[str]:
    total = _scalar(conn, "SELECT COUNT(*) FROM memories")
    if not total:
        return [f"{label}: empty"]
    embedded = _scalar(conn, "SELECT COUNT(*) FROM memories WHERE embedding IS NOT NULL")
    superseded = _scalar(conn, f"SELECT COUNT(*) FROM memories WHERE NOT ({_ACTIVE})")
    anchored = _scalar(conn,
                       "SELECT COUNT(*) FROM memories WHERE anchor IS NOT NULL AND anchor != ''")
    lines = [f"{label}: {total} total  ({embedded} embedded, {superseded} superseded, "
             f"{anchored} anchored)"]
    lines.append("  by type: " + ", ".join(
        f"{r['type']}:{r['n']}" for r in conn.execute(
            "SELECT type, COUNT(*) AS n FROM memories GROUP BY type ORDER BY n DESC")))
    src = list(conn.execute(
        "SELECT COALESCE(source_tool, '?') AS s, COUNT(*) AS n FROM memories "
        "GROUP BY s ORDER BY n DESC"))
    lines.append("  by source: " + ", ".join(f"{r['s']}:{r['n']}" for r in src))
    return lines


def _recall_section(conn, label: str = "Recall") -> list[str]:
    total = _scalar(conn, "SELECT COUNT(*) FROM memories")
    if not total:
        return []
    recalls = _scalar(conn, "SELECT COALESCE(SUM(access_count), 0) FROM memories")
    never = _scalar(conn, "SELECT COUNT(*) FROM memories WHERE access_count = 0")
    lines = [f"{label}: {recalls} total recall(s); {never}/{total} never recalled"]
    top = list(conn.execute(
        "SELECT id, type, content, access_count FROM memories "
        "WHERE access_count > 0 ORDER BY access_count DESC, id LIMIT 5"))
    if top:
        lines.append("  most recalled:")
        for r in top:
            snippet = " ".join(r["content"].split())[:60]
            lines.append(f"    #{r['id']} ({r['access_count']}x) [{r['type']}] {snippet}")
    else:
        lines.append("  most recalled: (nothing recalled yet)")
    return lines


def _roi_section(conn) -> list[str]:
    """Recall ROI from mined transcripts; empty until something was scanned."""
    from memguard import roi  # noqa: PLC0415 - keep report import-light

    if not _scalar(conn, "SELECT COUNT(*) FROM recall_roi"):
        return []
    return roi.format_summary(conn).splitlines()


def _contrast_section(conn) -> list[str]:
    """Causal counterpart of the ROI line; empty until `memguard contrast` ran."""
    from memguard import contrast  # noqa: PLC0415 - keep report import-light

    if not _scalar(conn, "SELECT COUNT(*) FROM contrast_results"):
        return []
    return contrast.format_summary(conn).splitlines()


def _stale_active_section(conn, root: Optional[Path]) -> list[str]:
    """Cross-check two signals MemGuard already tracks separately but never
    against each other: `doctor:anchors` (is this memory's claim about the
    code still true?) and access_count (is anyone still relying on it?). An
    orphaned anchor nobody ever recalls is stale but harmless; an orphaned
    anchor recalled every session is actively feeding the agent an outdated
    fact - the "confidently wrong" case (borrowed from an audit-skill idea
    seen on X: cross claims-vs-reality with what's actually in active use,
    read 2026-07-24). Age alone is deliberately NOT used as a staleness
    signal here - unlike a personal wiki's time-bound data feeds, a decision
    or convention in this memory model stays true indefinitely; only a
    broken anchor is a reliable "this claim may no longer hold" signal."""
    if root is None:
        return []
    rows = conn.execute(
        f"SELECT id, type, content, anchor, access_count FROM memories "
        f"WHERE {_ACTIVE} AND anchor IS NOT NULL AND anchor != '' "
        "ORDER BY access_count DESC").fetchall()
    if not rows:
        return []
    from memguard import doctor  # noqa: PLC0415 - keep report import-light

    orphaned = [r for r in rows if doctor.anchor_orphaned(root, r["anchor"])]
    if not orphaned:
        return []
    active = [r for r in orphaned if r["access_count"] > 0]
    lines = [f"Stale but active: {len(orphaned)} anchored memorie(s) orphaned "
             f"(code moved/deleted); {len(active)} of those still actively recalled "
             "- these are the ones most likely to confidently wrong-answer you:"]
    for r in active[:8]:
        snippet = " ".join(r["content"].split())[:60]
        lines.append(f"    #{r['id']} ({r['access_count']}x) [{r['type']}] "
                     f"anchor '{r['anchor']}': {snippet}")
    if not active:
        lines.append("    (none recalled yet - lower risk, but still worth a fix/supersede)")
    return lines


def _rules_section(conn, root: Optional[Path]) -> list[str]:
    loaded = rules_mod.load_rules(root)
    # Claim checks share the table but are not rules.yaml rules; without this
    # filter every one of their firings would be listed as a "(removed rule)".
    fires = {(r["rule_id"], r["kind"]): r["n"] for r in conn.execute(
        "SELECT rule_id, kind, COUNT(*) AS n FROM rule_events "
        "WHERE kind != ? GROUP BY rule_id, kind", (verify_mod.RULE_KIND,))}
    total_by_rule: dict[str, int] = {}
    for (rid, _kind), n in fires.items():
        total_by_rule[rid] = total_by_rule.get(rid, 0) + n
    if not loaded and not total_by_rule:
        return ["Rules: none configured"]
    lines = ["Rules:"]
    self_id = rules_mod.SELF_PROTECT_RULE_ID
    cb_id = rules_mod.CIRCUIT_BREAKER_RULE_ID
    if loaded or self_id in total_by_rule:
        self_on = not bool((load_config(root).get("rules") or {}).get("allow_self_edit", False))
        self_state = "on " if self_on else "off"
        self_n = total_by_rule.get(self_id, 0)
        self_fired = f"{self_n} firing(s)" if self_n else "never fired"
        lines.append(f"  [{self_state}] {self_id:<22} {'(built-in)':<20} {self_fired}")
    if cb_id in total_by_rule:
        cb_on = int((load_config(root).get("evidence") or {}).get(
            "circuit_breaker_threshold", 3)) > 0
        cb_state = "on " if cb_on else "off"
        lines.append(f"  [{cb_state}] {cb_id:<22} {'(built-in)':<20} "
                     f"{total_by_rule[cb_id]} firing(s)")
    for r in loaded:
        state = "on " if r.enabled else "off"
        n = total_by_rule.get(r.id, 0)
        fired = f"{n} firing(s)" if n else "never fired"
        lines.append(f"  [{state}] {r.id:<22} {r.type:<20} {fired}")
    known = {r.id for r in loaded} | {self_id, cb_id}
    orphan = {rid: n for rid, n in total_by_rule.items() if rid not in known}
    for rid, n in sorted(orphan.items(), key=lambda kv: -kv[1]):
        lines.append(f"  [gone] {rid:<22} {'(removed rule)':<20} {n} firing(s)")
    return lines


def _claims_section(conn, root: Optional[Path]) -> list[str]:
    """Confabulated claims caught at Stop, and — first — whether the check was
    even armed. A firing count alone cannot tell "the agent never claimed an
    action it skipped" from "nobody ever switched this on", and for its whole
    existence up to 2026-08-13 this hook was the second case while looking
    like the first. Reporting the state is what makes the zero readable."""
    enabled = bool((load_config(root).get("verify") or {}).get("enabled", False))
    rows = list(conn.execute(
        "SELECT rule_id, COUNT(*) AS n, MIN(created_at) AS since FROM rule_events "
        "WHERE kind = ? GROUP BY rule_id ORDER BY n DESC", (verify_mod.RULE_KIND,)))
    if not enabled and not rows:
        return ["Claim checks: off - unmeasured (verify.enabled is false)"]
    state = "on" if enabled else "off (past firings below)"
    if not rows:
        return [f"Claim checks: {state} - no unbacked claim caught yet"]
    total = sum(r["n"] for r in rows)
    since = min(r["since"] for r in rows)
    lines = [f"Claim checks: {state} - {total} unbacked claim(s) since {since}"]
    lines.append("  " + ", ".join(f"{r['rule_id']}:{r['n']}" for r in rows))
    return lines


def _actions_section(conn) -> list[str]:
    """What the agent was actually allowed to do — empty until evidence is on."""
    total = _scalar(conn, "SELECT COUNT(*) FROM action_log")
    if not total:
        return []
    blocked = _scalar(conn, "SELECT COUNT(*) FROM action_log WHERE decision = 'block'")
    since = _scalar(conn, "SELECT MIN(created_at) FROM action_log")
    lines = [f"Actions: {total} guarded call(s) since {since} ({blocked} blocked)"]
    lines.append("  by tool: " + ", ".join(
        f"{r['tool']}:{r['n']}" for r in conn.execute(
            "SELECT tool, COUNT(*) AS n FROM action_log "
            "GROUP BY tool ORDER BY n DESC LIMIT 8")))
    return lines


def build_report(conn: sqlite3.Connection, root: Optional[Path],
                 user_conn: Optional[sqlite3.Connection] = None) -> str:
    """Project report; when *user_conn* is given, the ~/.memguard store is
    summarised too (memory + recall; rules stay project-only)."""
    sections = [_memory_section(conn), _recall_section(conn), _roi_section(conn),
                _contrast_section(conn), _stale_active_section(conn, root),
                _rules_section(conn, root), _claims_section(conn, root), _actions_section(conn)]
    if user_conn is not None:
        sections.append(_memory_section(user_conn, "User memory"))
        sections.append(_recall_section(user_conn, "User recall"))
    out: list[str] = []
    for sec in sections:
        if sec:
            out.extend(sec)
            out.append("")
    return "\n".join(out).rstrip()
