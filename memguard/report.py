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
                _rules_section(conn, root)]
    if user_conn is not None:
        sections.append(_memory_section(user_conn, "User memory"))
        sections.append(_recall_section(user_conn, "User recall"))
    out: list[str] = []
    for sec in sections:
        if sec:
            out.extend(sec)
            out.append("")
    return "\n".join(out).rstrip()
