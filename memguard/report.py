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
from memguard.memory import _ACTIVE  # one definition of "active" for the whole codebase


def record_rule_event(conn: sqlite3.Connection, rule_id: str, kind: str) -> None:
    """Log one rule firing (block / after_edit / before_stop). Best-effort."""
    conn.execute("INSERT INTO rule_events (rule_id, kind) VALUES (?, ?)", (rule_id, kind))
    conn.commit()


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
    fires = {(r["rule_id"], r["kind"]): r["n"] for r in conn.execute(
        "SELECT rule_id, kind, COUNT(*) AS n FROM rule_events GROUP BY rule_id, kind")}
    total_by_rule: dict[str, int] = {}
    for (rid, _kind), n in fires.items():
        total_by_rule[rid] = total_by_rule.get(rid, 0) + n
    if not loaded and not total_by_rule:
        return ["Rules: none configured"]
    lines = ["Rules:"]
    for r in loaded:
        state = "on " if r.enabled else "off"
        n = total_by_rule.get(r.id, 0)
        fired = f"{n} firing(s)" if n else "never fired"
        lines.append(f"  [{state}] {r.id:<22} {r.type:<20} {fired}")
    orphan = {rid: n for rid, n in total_by_rule.items()
              if rid not in {r.id for r in loaded}}
    for rid, n in sorted(orphan.items(), key=lambda kv: -kv[1]):
        lines.append(f"  [gone] {rid:<22} {'(removed rule)':<20} {n} firing(s)")
    return lines


def build_report(conn: sqlite3.Connection, root: Optional[Path],
                 user_conn: Optional[sqlite3.Connection] = None) -> str:
    """Project report; when *user_conn* is given, the ~/.memguard store is
    summarised too (memory + recall; rules stay project-only)."""
    sections = [_memory_section(conn), _recall_section(conn), _roi_section(conn),
                _stale_active_section(conn, root), _rules_section(conn, root)]
    if user_conn is not None:
        sections.append(_memory_section(user_conn, "User memory"))
        sections.append(_recall_section(user_conn, "User recall"))
    out: list[str] = []
    for sec in sections:
        if sec:
            out.extend(sec)
            out.append("")
    return "\n".join(out).rstrip()
