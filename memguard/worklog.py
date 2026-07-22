"""Work state that outlives a session: handoff + open questions (WP2).

Two things a markdown note could never enforce, so agents kept dropping them:

* **Handoff** — one overwritable object per project (goal / progress / next
  step). Survives `/clear` and context compaction; the next session (or the
  next tool) picks up exactly where the last left off.
* **Open questions** — a conflict or concern surfaced earlier must not vanish
  from status reports. Here it literally cannot: a question stays injected at
  every session start until someone closes it explicitly.

Storage is deliberately dumb (two small tables in the same project DB); the
value is that a *hook* re-surfaces this state every session, mechanising a rule
models followed only ~part of the time when it lived in CLAUDE.md.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from memguard.tokens import count_tokens


def _proj(project: Optional[str]) -> str:
    """Normalise the project key: None and '' are the same (single) project."""
    return project or ""


def _one_line(text: str) -> str:
    return " ".join(text.split())


# --------------------------------------------------------------------------- #
# handoff — single overwritable object per project
# --------------------------------------------------------------------------- #

def set_handoff(
    conn: sqlite3.Connection,
    *,
    goal: Optional[str] = None,
    progress: Optional[str] = None,
    next_step: Optional[str] = None,
    project: Optional[str] = None,
) -> None:
    """Upsert the handoff; an omitted field keeps its previous value.

    That merge is the ergonomic bit — an agent can update just the next step
    mid-task without restating the goal it set an hour ago.
    """
    conn.execute(
        "INSERT INTO handoff (project, goal, progress, next_step, updated_at) "
        "VALUES (?, ?, ?, ?, datetime('now')) "
        "ON CONFLICT(project) DO UPDATE SET "
        "  goal      = COALESCE(excluded.goal, handoff.goal), "
        "  progress  = COALESCE(excluded.progress, handoff.progress), "
        "  next_step = COALESCE(excluded.next_step, handoff.next_step), "
        "  updated_at = datetime('now')",
        (_proj(project), goal, progress, next_step),
    )
    conn.commit()


def get_handoff(conn: sqlite3.Connection, *,
                project: Optional[str] = None) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM handoff WHERE project = ?", (_proj(project),)).fetchone()


def clear_handoff(conn: sqlite3.Connection, *, project: Optional[str] = None) -> bool:
    cur = conn.execute("DELETE FROM handoff WHERE project = ?", (_proj(project),))
    conn.commit()
    return cur.rowcount > 0


# --------------------------------------------------------------------------- #
# open questions — persist until explicitly closed
# --------------------------------------------------------------------------- #

def add_question(conn: sqlite3.Connection, question: str, *,
                 project: Optional[str] = None) -> int:
    if not question or not question.strip():
        raise ValueError("empty question")
    cur = conn.execute(
        "INSERT INTO open_questions (project, question) VALUES (?, ?)",
        (_proj(project), question.strip()))
    conn.commit()
    return int(cur.lastrowid)


def list_questions(conn: sqlite3.Connection, *, project: Optional[str] = None,
                   status: Optional[str] = "open") -> list[sqlite3.Row]:
    """Questions for a project; status=None returns every status."""
    sql = "SELECT * FROM open_questions WHERE project = ?"
    params: list[object] = [_proj(project)]
    if status is not None:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY created_at, id"
    return conn.execute(sql, params).fetchall()


def close_question(conn: sqlite3.Connection, qid: int) -> bool:
    """Close one open question by id. False if it was absent or already closed."""
    cur = conn.execute(
        "UPDATE open_questions SET status = 'closed', closed_at = datetime('now') "
        "WHERE id = ? AND status = 'open'", (qid,))
    conn.commit()
    return cur.rowcount > 0


# --------------------------------------------------------------------------- #
# session-start rendering
# --------------------------------------------------------------------------- #

def render_block(conn: sqlite3.Connection, *, project: Optional[str] = None,
                 budget: int = 250) -> str:
    """The `<memguard-worklog>` block injected at session start; "" when there
    is no handoff and no open question to show."""
    handoff = get_handoff(conn, project=project)
    questions = list_questions(conn, project=project, status="open")
    if handoff is None and not questions:
        return ""

    lines = ["<memguard-worklog>"]
    used = count_tokens(lines[0])

    def _emit(line: str) -> bool:
        nonlocal used
        t = count_tokens(line)
        if used + t > budget:
            return False
        lines.append(line)
        used += t
        return True

    if handoff is not None:
        _emit(f"Handoff (updated {handoff['updated_at']}):")
        for label, key in (("Goal", "goal"), ("Progress", "progress"), ("Next", "next_step")):
            val = handoff[key]
            if val:
                _emit(f"  {label}: {_one_line(val)}")

    if questions:
        _emit(f"Open questions ({len(questions)}) - resolve or carry forward, "
              f"do NOT silently drop:")
        for q in questions:
            if not _emit(f"  #{q['id']} {_one_line(q['question'])}"):
                break

    if len(lines) == 1:  # everything got budgeted out
        return ""
    lines.append("</memguard-worklog>")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# WP7/K1: per-client SessionStart watermark (delta injection)
# --------------------------------------------------------------------------- #

def get_watermark(conn: sqlite3.Connection, client: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM session_watermark WHERE client = ?", (client,)).fetchone()


def set_watermark(conn: sqlite3.Connection, client: str, *,
                  last_memory_id: Optional[int] = None,
                  worklog_hash: Optional[str] = None) -> None:
    """Upsert the watermark; an omitted field keeps its previous value (same
    COALESCE-merge idiom as set_handoff)."""
    conn.execute(
        "INSERT INTO session_watermark (client, last_memory_id, worklog_hash, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT(client) DO UPDATE SET "
        "  last_memory_id = COALESCE(excluded.last_memory_id, session_watermark.last_memory_id), "
        "  worklog_hash   = COALESCE(excluded.worklog_hash, session_watermark.worklog_hash), "
        "  updated_at = datetime('now')",
        (client, last_memory_id, worklog_hash),
    )
    conn.commit()
