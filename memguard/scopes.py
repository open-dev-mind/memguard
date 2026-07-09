"""User + project memory scopes (WP5).

Two physical stores, unioned at read time:
  * project — `<root>/.memguard/memory.db`, shared by everyone on this repo;
  * user    — `~/.memguard/memory.db`, your own memory across every project
              (personal conventions, preferences, cross-project lessons).

Scope is the store a memory lives in, not a column — no migration, one source
of truth. This module is the only place that knows about both stores; the core
`memory` layer stays single-connection. Reads union project-then-user and tag
each row with its scope; a write is routed to exactly one store.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from memguard import db
from memguard import memory as mem

SCOPES = ("project", "user", "both")


def _project_conn(root: Optional[Path]):
    if root is None:
        return None
    path = root / db.DIR_NAME / db.DB_NAME
    return db.connect(path, create=False) if path.exists() else None


def user_conn(*, create: bool = False):
    """Open the global ~/.memguard store. None when absent and not creating."""
    path = db.user_db_path()
    if not path.exists() and not create:
        return None
    return db.connect(path)


def _read_conns(root: Optional[Path], scope: str) -> list[tuple[str, object]]:
    """(name, conn) for each store to read, project before user. Skips absent ones."""
    out: list[tuple[str, object]] = []
    if scope in ("project", "both"):
        c = _project_conn(root)
        if c is not None:
            out.append(("project", c))
    if scope in ("user", "both"):
        c = user_conn()
        if c is not None:
            out.append(("user", c))
    return out


def write_conn(root: Optional[Path], scope: str):
    """Open the store a new memory should be written to (creating the user DB)."""
    if scope == "user":
        return db.connect(db.user_db_path())
    if root is None:
        raise FileNotFoundError("no .memguard project here (run `memguard init`)")
    return db.connect(root / db.DIR_NAME / db.DB_NAME)


def search(root: Optional[Path], query: str, *, mode: str = "hybrid", limit: int = 5,
           mtype: Optional[str] = None, project: Optional[str] = None,
           cfg: Optional[dict] = None, scope: str = "both", touch: bool = True,
           match_any: bool = False) -> list[dict]:
    """Search across the requested scopes; each hit carries a 'scope' key."""
    out: list[dict] = []
    for name, conn in _read_conns(root, scope):
        try:
            for r in mem.search(conn, query, mode=mode, limit=limit, mtype=mtype,
                                project=project, cfg=cfg, touch_hits=touch,
                                match_any=match_any):
                row = dict(r)
                row["scope"] = name
                out.append(row)
        finally:
            conn.close()
    return out


def build_context(root: Optional[Path], *, budget: int = 1500, query: Optional[str] = None,
                  project: Optional[str] = None, cfg: Optional[dict] = None,
                  scope: str = "both") -> str:
    """A context block per non-empty scope (project first), each within *budget*."""
    blocks: list[str] = []
    for name, conn in _read_conns(root, scope):
        header = "# Project memory" if name == "project" else "# User memory"
        try:
            block = mem.build_context(conn, budget=budget, query=query, project=project,
                                      cfg=cfg, header=header)
        finally:
            conn.close()
        if block:
            blocks.append(block)
    return "\n\n".join(blocks)
