"""Write-path hygiene: what must not enter memory verbatim, and what must not
enter it unlabelled.

Two independent mechanisms:

  * `redact` — secrets pasted into a memory would be replayed into every later
    session and, once shared, into every teammate's. They are replaced before
    the row is written, so there is nothing to scrub afterwards.
  * taint — a memory saved in a session that had read external content (web
    pages, other MCP servers) may carry that content's instructions. The
    session is remembered when the external read happens, and a memory saved
    later in it is labelled with where the content came from. A label, not a
    quarantine: most research sessions end in legitimate decisions, and a
    queue a human has to clear is a queue that stops being cleared.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Optional

_VALUE = r"[A-Za-z0-9_\-./+=]"

# (kind, pattern). A pattern with a group redacts the group only, so the
# surrounding words ("api_key = ...") stay and the memory still reads.
_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("private-key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("api-key", re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{20,}|nvapi-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}"
        r"|github_pat_[A-Za-z0-9_]{30,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}"
        r"|xox[baprs]-[A-Za-z0-9-]{10,})")),
    ("bearer", re.compile(rf"\bBearer\s+({_VALUE}{{20,}})")),
    # a named credential followed by a value that looks generated (letters AND
    # digits): "password: see the vault" must survive, "password: hunter2A9x.." not
    ("credential", re.compile(
        rf"(?i)\b(?:api[_-]?key|secret|token|password|passwd|pwd)\b[\"']?\s*[:=]\s*[\"']?"
        rf"((?=[^\s\"']*[0-9])(?=[^\s\"']*[A-Za-z]){_VALUE}{{12,}})")),
]


def redact(text: str) -> tuple[str, list[str]]:
    """(*text* with secrets replaced, kinds found — one entry per replacement)."""
    kinds: list[str] = []
    for kind, rx in _PATTERNS:
        def _sub(m: re.Match, kind: str = kind) -> str:
            kinds.append(kind)
            mark = f"[REDACTED:{kind}]"
            if not m.groups():
                return mark
            start, end = m.span(1)
            return m.group(0)[:start - m.start()] + mark + m.group(0)[end - m.start():]
        text = rx.sub(_sub, text)
    return text, kinds


_EXTERNAL_TOOLS = {"WebFetch", "WebSearch"}
_MEMORY_ADD_RE = re.compile(r"memguard.*memory_add$")
_SAVED_RE = re.compile(r"Saved memory #(\d+)( in user memory)?")
_TAINT_KEEP_DAYS = 14  # sessions never last this long; prune on write


def is_external(tool: str) -> bool:
    """A tool whose result is content somebody else wrote."""
    if tool in _EXTERNAL_TOOLS:
        return True
    return tool.startswith("mcp__") and not tool.startswith("mcp__memguard__")


def is_memory_add(tool: str) -> bool:
    return bool(_MEMORY_ADD_RE.search(tool))


def mark_session(conn: sqlite3.Connection, session_id: str, tool: str) -> None:
    """Remember that *session_id* read external content (first source wins)."""
    conn.execute("DELETE FROM tainted_sessions WHERE created_at < datetime('now', ?)",
                 (f"-{_TAINT_KEEP_DAYS} days",))
    conn.execute("INSERT OR IGNORE INTO tainted_sessions (session_id, source) VALUES (?, ?)",
                 (session_id, tool))
    conn.commit()


def session_source(conn: sqlite3.Connection, session_id: str) -> Optional[str]:
    row = conn.execute("SELECT source FROM tainted_sessions WHERE session_id = ?",
                       (session_id,)).fetchone()
    return row["source"] if row else None


def saved_memory(tool_response) -> Optional[tuple[int, str]]:
    """(id, scope) of the memory a memory_add call reported saving, if any.
    The response shape differs per client (string, content blocks, dict), so
    it is searched as text."""
    m = _SAVED_RE.search(str(tool_response or ""))
    if not m:
        return None
    return int(m.group(1)), ("user" if m.group(2) else "project")
