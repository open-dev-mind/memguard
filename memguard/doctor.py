"""`memguard doctor` - one command that surfaces the silent failures.

Every integration point MemGuard has (config, .env/API key, embedding coverage,
MCP registrations across five tools, Claude/Kimi hooks, the DB, rules.yaml) can be
misconfigured in a way that *looks* fine: the agent just quietly runs without
memory, or embeds against a dead model, or a CLI confabulates having memory it
never registered. `doctor` probes each one and prints OK/WARN/FAIL so the
failure is loud instead of silent.

The checks reuse `bootstrap`'s path detection and `rules`/`config` validation
on purpose — doctor and `init` must agree on where every config file lives, or
doctor would green-light a registration `init` never actually writes.
"""

from __future__ import annotations

import glob as _glob
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Callable, Optional

import yaml

from memguard import __version__, bootstrap, db
from memguard import memory as mem
from memguard import rules as rules_mod
from memguard.config import CONFIG_NAME
from memguard.embed import EmbedError, embed_texts, resolve_provider

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"


@dataclass
class Check:
    name: str
    status: str          # OK | WARN | FAIL | SKIP
    detail: str
    fixable: bool = False  # can `doctor --fix` (re-running init merges) repair it


def _server_registered(path: Path) -> bool:
    data = bootstrap._load_json(path)
    return "memguard" in (data.get("mcpServers") or {})


def _check_config(root: Path) -> Check:
    """Detect the *silent* fallback to defaults: an unparseable or non-mapping
    config.yaml still 'works', just with the wrong model/dim behind your back."""
    path = root / db.DIR_NAME / CONFIG_NAME
    if not path.exists():
        return Check("config.yaml", WARN, "missing - using built-in defaults")
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        return Check("config.yaml", FAIL,
                     f"unparseable, silently ignored ({' '.join(str(exc).split())[:80]})")
    if not isinstance(loaded, dict):
        return Check("config.yaml", FAIL, "top level is not a mapping - silently ignored")
    emb = loaded.get("embedding")
    if emb is not None and not isinstance(emb, dict):
        return Check("config.yaml", FAIL, "'embedding' is not a mapping - silently ignored")
    dim = (emb or {}).get("dim")
    if dim is not None and not isinstance(dim, int):
        return Check("config.yaml", WARN, f"embedding.dim is not an integer ({dim!r})")
    return Check("config.yaml", OK, "parses cleanly")


def _check_env_key(cfg: dict, *, probe: bool) -> Check:
    """Resolve the provider and, for NVIDIA, make one real embedding call so a
    dead key/model (401 / 410 EOL) fails here instead of silently degrading."""
    provider = resolve_provider(cfg)
    if provider == "none":
        return Check("embedding key", WARN,
                     "no provider - embeddings disabled, memory is FTS-only "
                     "(set NVIDIA_API_KEY in .env to enable vectors)")
    if provider == "local":
        return Check("embedding key", OK, "provider=local (sentence-transformers)")
    if not probe:
        return Check("embedding key", OK, f"provider={provider} (probe skipped)")
    model = cfg["embedding"].get("model", "?")
    try:
        embed_texts(["memguard doctor probe"], cfg=cfg)
    except EmbedError as exc:
        return Check("embedding key", FAIL,
                     f"provider={provider} model={model}: {' '.join(str(exc).split())[:120]}")
    return Check("embedding key", OK, f"provider={provider} model={model} - live call OK")


def _check_coverage(conn, cfg: dict) -> Check:
    st = mem.stats(conn)
    total, embedded = st["total"], st["embedded"]
    if total == 0:
        return Check("embedding coverage", OK, "no memories yet")
    if resolve_provider(cfg) == "none":
        return Check("embedding coverage", SKIP,
                     f"{total} memories, FTS-only (no provider)")
    if embedded < total:
        return Check("embedding coverage", WARN,
                     f"{embedded}/{total} embedded - run `memguard reembed` for the rest",
                     fixable=False)
    return Check("embedding coverage", OK, f"{embedded}/{total} embedded")


def _check_project_mcp(root: Path, name: str, rel: str) -> Check:
    path = root / rel
    if _server_registered(path):
        return Check(name, OK, f"{rel} registers memguard")
    if path.exists():
        return Check(name, FAIL, f"{rel} exists but memguard is not registered",
                     fixable=True)
    return Check(name, FAIL, f"{rel} missing - MCP server not registered", fixable=True)


def _check_global_mcp(name: str, paths: list[Path]) -> Check:
    """Cline/Antigravity: only meaningful when the tool is installed. A detected
    install with no registration is exactly the 'CLI confabulates memory' bug."""
    if not paths:
        return Check(name, SKIP, "not detected on this machine")
    missing = [p for p in paths if not _server_registered(p)]
    if missing:
        return Check(name, FAIL,
                     f"{len(missing)}/{len(paths)} config(s) missing memguard "
                     f"(e.g. {missing[0]})", fixable=True)
    return Check(name, OK, f"registered in {len(paths)} config(s)")


def _check_kimi_mcp(root: Path) -> Check:
    """Project-level `.kimi-code/mcp.json` — WARN (not FAIL) when absent:
    Kimi's MCP also works via a user-level registration, and this file only
    exists for projects that opted into the project-level one."""
    rel = ".kimi-code/mcp.json"
    path = root / rel
    if _server_registered(path):
        return Check("kimi mcp", OK, f"{rel} registers memguard")
    return Check("kimi mcp", WARN, f"{rel} does not register memguard", fixable=True)


def _check_codex_mcp(root: Path) -> Check:
    """Project-level `.codex/config.toml` — WARN when absent or missing memguard."""
    rel = ".codex/config.toml"
    path = root / rel
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError:
        text = ""
    if bootstrap._CODEX_MEMGUARD_RE.search(text):
        return Check("codex mcp", OK, f"{rel} registers memguard")
    return Check("codex mcp", WARN, f"{rel} does not register memguard", fixable=True)


_RUNNERS = {"npx": "npx", "bunx": "bunx", "uvx": "uvx"}
# Flags whose VALUE names the package the runner fetches.
_PKG_FLAGS = {"-p", "--package", "--from"}
_PINNED_RE = re.compile(r".@\d|==\d")


def _runner_package(args: list[str], runner: str) -> Optional[str]:
    """The package an `npx`/`uvx` launch fetches: the value of a package flag,
    else the first positional. Later positionals belong to the server itself
    (a directory to serve, a URL), not to the runner."""
    it = iter(args)
    for a in it:
        if a in _PKG_FLAGS:
            return next(it, None)
        if a.startswith("--package=") or a.startswith("--from="):
            return a.split("=", 1)[1]
        if not a.startswith("-"):
            return a
    return None


def _is_pinned(pkg: str) -> bool:
    # local paths and URLs are not registry lookups that can drift
    if pkg.startswith((".", "/", "~")) or "://" in pkg or re.match(r"^[A-Za-z]:[\\/]", pkg):
        return True
    return _PINNED_RE.search(pkg) is not None


def _check_foreign_mcp(root: Path) -> Optional[Check]:
    """Audit third-party MCP servers in project configs for inline secrets or
    unpinned remote execution. Silent when no third-party servers exist."""
    from memguard import hygiene  # noqa: PLC0415

    foreign: set[str] = set()
    problems: list[str] = []
    for rel in (".mcp.json", ".gemini/settings.json", ".kimi-code/mcp.json"):
        data = bootstrap._load_json(root / rel)
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            continue
        for name, cfg in servers.items():
            if name == "memguard" or not isinstance(cfg, dict):
                continue
            foreign.add(name)
            env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
            env_blob = " ".join(f"{k}={v}" for k, v in env.items())
            if env_blob and hygiene.redact(env_blob)[1]:
                problems.append(f"{name} ({rel}): inline secret in env")
            raw_args = cfg.get("args") if isinstance(cfg.get("args"), list) else []
            args = [str(a) for a in raw_args]
            if args and hygiene.redact(" ".join(args))[1]:
                problems.append(f"{name} ({rel}): inline secret in args")
            # Windows flavour on every OS: it splits on both separators, and a
            # config written on one machine is audited on another
            command = PureWindowsPath(str(cfg.get("command") or ""))
            runner = _RUNNERS.get(command.stem.lower())
            if runner:
                pkg = _runner_package(args, runner)
                if pkg and not _is_pinned(pkg):
                    problems.append(f"{name} ({rel}): unpinned `{runner}` package {pkg}")
    if not foreign:
        return None
    if problems:
        return Check("foreign mcp", WARN, "; ".join(problems))
    names = ", ".join(sorted(foreign))
    return Check("foreign mcp", OK, f"{len(foreign)} third-party server(s) audited ({names})")


def _check_kimi_hooks(home: Path) -> Check:
    """Kimi's hooks are user-level only, so the check matters only when Kimi
    is installed — same detection as bootstrap's merge."""
    path = bootstrap._kimi_config_path(home)
    if path is None:
        return Check("kimi hooks", SKIP, "Kimi Code not detected on this machine")
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError:
        text = ""
    if bootstrap.HOOK_MARKER in text:
        return Check("kimi hooks", OK, f"hooks registered in {path}")
    return Check("kimi hooks", WARN, f"{path} has no memguard hooks", fixable=True)


def _check_hooks(root: Path) -> Check:
    path = root / ".claude" / "settings.json"
    data = bootstrap._load_json(path)
    hooks = data.get("hooks") or {}
    present = {
        event for event, entries in hooks.items()
        if any(bootstrap.HOOK_MARKER in (h.get("command") or "")
               for entry in entries for h in (entry.get("hooks") or []))
    }
    missing = [e for e in bootstrap.HOOK_DEFS if e not in present]
    if not path.exists():
        return Check("claude hooks", FAIL,
                     ".claude/settings.json missing - no rule enforcement / recall",
                     fixable=True)
    if missing:
        return Check("claude hooks", FAIL,
                     f"{len(missing)} hook event(s) not registered: {', '.join(missing)}",
                     fixable=True)
    return Check("claude hooks", OK, f"all {len(bootstrap.HOOK_DEFS)} events registered")


def _check_hook_matchers(root: Path, home: Optional[Path] = None) -> Check:
    """Its own check, not a status of `claude hooks`: the hooks do run, they
    just are not shown every tool the current release wants them to see."""
    data = bootstrap._load_json(root / ".claude" / "settings.json")
    stale = list(bootstrap.stale_claude_matchers(data))
    if home is not None:
        kpath = bootstrap._kimi_config_path(home)
        if kpath is not None and kpath.exists():
            try:
                ktext = kpath.read_text(encoding="utf-8")
            except OSError:
                ktext = ""
            for ev in bootstrap.stale_kimi_matchers(ktext):
                stale.append(f"kimi:{ev}")
    if stale:
        return Check("hook matchers", WARN,
                     f"matcher from an older release on: {', '.join(stale)} - "
                     "the hook is not shown every tool it handles now", fixable=True)
    return Check("hook matchers", OK, "matchers cover the tools each hook handles")


def _registered_hook_exe(root: Path) -> Optional[str]:
    """Interpreter the registered hook command actually launches, quotes stripped."""
    data = bootstrap._load_json(root / ".claude" / "settings.json")
    for entries in (data.get("hooks") or {}).values():
        for entry in entries:
            for h in (entry.get("hooks") or []):
                cmd = h.get("command") or ""
                if bootstrap.HOOK_MARKER in cmd:
                    return cmd.split(bootstrap.HOOK_MARKER, 1)[0].strip().strip("\"'")
    return None


def _check_hook_python(root: Path, *, probe: bool) -> Check:
    """The registered hook command must launch an interpreter that can run
    memguard — `python` on the user's PATH is not necessarily the interpreter
    memguard was pip-installed into, and a mismatch fails silently per call."""
    exe = _registered_hook_exe(root)
    if exe is None:
        return Check("hook python", SKIP, "no memguard hook command registered")
    if not probe:
        return Check("hook python", SKIP, f"{exe} (probe skipped)")
    try:
        proc = subprocess.run([exe, "-m", "memguard", "--version"],
                              capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return Check("hook python", WARN,
                     f"{exe} cannot run: {exc} - fix the interpreter in "
                     ".claude/settings.json or rerun `memguard init`")
    if proc.returncode == 0:
        return Check("hook python", OK, f"{exe} runs memguard")
    return Check("hook python", WARN,
                 f"{exe} cannot run memguard (exit {proc.returncode}) - hooks would fail; "
                 "install memguard into that interpreter or rerun `memguard init`")


_LATENCY_WARN_MS = 750  # above this, per-call hook overhead is a real tax


def _check_hook_latency(root: Path, *, probe: bool) -> Check:
    """Measured gate for the 'port hooks to a compiled binary' decision: the
    hook process starts on every guarded tool call, so its cold-start IS the
    per-call overhead. Median of 3 runs of the cheapest event."""
    import time  # noqa: PLC0415

    exe = _registered_hook_exe(root)
    if exe is None:
        return Check("hook latency", SKIP, "no memguard hook command registered")
    if not probe:
        return Check("hook latency", SKIP, "probe skipped")
    times: list[float] = []
    for _ in range(3):
        t0 = time.perf_counter()
        try:
            subprocess.run([exe, "-m", "memguard", "hook", "pre-tool-use"],
                           input=b"{}", capture_output=True, timeout=30, cwd=root)
        except (OSError, subprocess.SubprocessError) as exc:
            return Check("hook latency", WARN, f"cannot measure: {exc}")
        times.append((time.perf_counter() - t0) * 1000)
    ms = sorted(times)[1]
    if ms > _LATENCY_WARN_MS:
        return Check("hook latency", WARN,
                     f"median {ms:.0f} ms per hook call - heavy; consider a "
                     "compiled hook shim (this is the measurement that gates it)")
    return Check("hook latency", OK, f"median {ms:.0f} ms per hook call")


def _check_git_hooks(root: Path) -> Check:
    """`.git/hooks/pre-commit`/`pre-push` shims — `_install_git_hooks` only
    writes a MISSING one, it never notices an existing shim has drifted from
    the current template (version upgrade changed it, or the interpreter path
    it embeds moved), so that drift was previously silent and permanent
    (consult #58 backlog item 2)."""
    if not (root / ".git" / "hooks").is_dir():
        return Check("git hooks", SKIP, "not a git repository")
    from memguard.gitguard import GIT_HOOKS  # noqa: PLC0415

    missing, stale, foreign = [], [], []
    for hook in GIT_HOOKS:
        path = root / ".git" / "hooks" / hook
        if not path.exists():
            missing.append(hook)
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if bootstrap.GIT_HOOK_MARKER not in text:
            foreign.append(hook)
        elif text != bootstrap.git_hook_shim_text(hook):
            stale.append(hook)
    if missing or stale:
        parts = []
        if missing:
            parts.append(f"{len(missing)} missing ({', '.join(missing)})")
        if stale:
            parts.append(f"{len(stale)} outdated ({', '.join(stale)})")
        return Check("git hooks", WARN,
                     "; ".join(parts) + " - run `memguard doctor --fix`", fixable=True)
    if foreign:
        return Check("git hooks", WARN,
                     f"{len(foreign)} foreign hook(s) not managed by memguard "
                     f"({', '.join(foreign)}) - protect_branch is not enforced there")
    return Check("git hooks", OK, f"all {len(GIT_HOOKS)} shim(s) up to date")


def _check_hook_heartbeat(conn) -> Check:
    """`claude hooks`/`kimi hooks` only prove the config FILE is correct —
    this proves a live session actually called one. A gap between the two
    (registered but zero heartbeat) means something is silently broken end to
    end: wrong interpreter escaping doctor's own probe, a client-side bug, or
    simply no session has run here yet (consult #58 backlog item 2)."""
    row = conn.execute(
        "SELECT COUNT(*) AS n, MAX(last_seen_at) AS last FROM hook_heartbeat").fetchone()
    if not row or not row["n"]:
        return Check("hook heartbeat", WARN,
                     "no recorded hook invocation yet - expected right after `init`; "
                     "if it still says this after a real session, hooks look "
                     "registered but are not actually firing")
    return Check("hook heartbeat", OK, f"last seen {row['last']} UTC")


def _check_mcp_version(conn) -> Optional[Check]:
    """Is the MCP server this project talks to running the installed version?

    It is a long-lived process, so after an upgrade the client keeps the old
    one until restarted — and an old server drops arguments its schema does
    not know instead of rejecting them, so a new field silently stores NULL.
    Nothing to say until a server has actually handshaken here."""
    rows = [r for r in conn.execute(
        "SELECT client, version, last_seen_at FROM hook_heartbeat WHERE event = 'mcp'")]
    if not rows:
        return None
    stale = [r for r in rows if r["version"] and r["version"] != __version__]
    if not stale:
        return Check("mcp server", OK, f"running {__version__} (installed version)")
    where = ", ".join(f"{r['client'] or 'unknown client'}: {r['version']}" for r in stale)
    return Check("mcp server", WARN,
                 f"last handshake reported {where}, but {__version__} is installed - "
                 "restart the AI client, or its agents keep using the old tool "
                 "schema and new arguments are dropped silently")


def _check_db(root: Path) -> tuple[Check, Optional[object]]:
    path = root / db.DIR_NAME / db.DB_NAME
    if not path.exists():
        return Check("database", FAIL, "memory.db missing - run `memguard init`"), None
    try:
        conn = db.connect(path, create=False)  # doctor reports, never creates
        row = conn.execute("PRAGMA quick_check").fetchone()
    except Exception as exc:  # noqa: BLE001 - report any corruption as a check failure
        return Check("database", FAIL, f"cannot open/verify: {exc}"), None
    result = row[0] if row else "?"
    if result != "ok":
        conn.close()
        return Check("database", FAIL, f"integrity check: {result}"), None
    return Check("database", OK, "quick_check ok"), conn


def _check_worktree(root: Path) -> Check:
    """Worktree context: is this session redirected to the main checkout, and
    did the pre-redirect era leave a stray DB here whose memories are now
    invisible? (The stray is what `git worktree remove` silently destroys.)"""
    try:
        candidate = db.find_root(redirect=False)
    except db.WorktreeError as exc:
        return Check("worktree", FAIL, str(exc))
    if candidate is None or candidate.resolve() == root.resolve():
        return Check("worktree", OK, "regular checkout (no worktree redirect)")
    stray = candidate / db.DIR_NAME / db.DB_NAME
    if stray.exists():
        return Check("worktree", FAIL,
                     f"stray {db.DIR_NAME}/{db.DB_NAME} in this worktree "
                     "(pre-redirect era) - its memories are invisible and die "
                     "with the worktree; `memguard doctor --fix` merges them "
                     "into the main store", fixable=True)
    return Check("worktree", OK, f"linked worktree - using main store at {root}")


# Columns carried over when merging a stray worktree DB; ids are per-store, so
# supersedes_id is deliberately dropped (it would point at the wrong memory).
_MERGE_COLUMNS = ("type", "content", "project", "tags", "embedding",
                  "created_at", "source_tool", "session", "anchor", "intent")


def merge_stray_worktree_db(root: Path, echo: Callable[[str], None]) -> None:
    """Fold a pre-redirect worktree DB into the main store, then park it as
    `.bak`. Dedup by exact content: same fact already in main is skipped."""
    try:
        candidate = db.find_root(redirect=False)
    except db.WorktreeError:
        return
    if candidate is None or candidate.resolve() == root.resolve():
        return
    stray_path = candidate / db.DIR_NAME / db.DB_NAME
    if not stray_path.exists():
        return
    main = db.connect(root / db.DIR_NAME / db.DB_NAME)
    stray = db.connect(stray_path, create=False)
    copied = skipped = 0
    try:
        for r in stray.execute("SELECT * FROM memories").fetchall():
            if main.execute("SELECT 1 FROM memories WHERE content = ?",
                            (r["content"],)).fetchone():
                skipped += 1
                continue
            main.execute(
                f"INSERT INTO memories ({', '.join(_MERGE_COLUMNS)}) "
                f"VALUES ({', '.join('?' * len(_MERGE_COLUMNS))})",
                tuple(r[c] for c in _MERGE_COLUMNS))
            copied += 1
        main.commit()
    finally:
        stray.close()
        main.close()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(stray_path) + suffix)
        if p.exists():
            p.rename(str(p) + f".stray-{stamp}.bak")
    echo(f"  merge  stray worktree DB: {copied} copied, {skipped} already in "
         f"main -> {db.DB_NAME}.stray-{stamp}.bak")


_ANCHOR_SKIP_DIRS = {".git", ".memguard", "node_modules", ".venv", "venv",
                     "__pycache__", "dist", "build", ".mypy_cache", ".pytest_cache"}
_ANCHOR_MAX_FILES = 3000
_ANCHOR_MAX_BYTES = 1_000_000


def _grep_hit(root: Path, rx: "re.Pattern") -> bool:
    """Bounded content search: True as soon as any text file matches *rx*."""
    checked = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _ANCHOR_SKIP_DIRS]
        for fn in filenames:
            checked += 1
            if checked > _ANCHOR_MAX_FILES:
                return False
            fp = Path(dirpath) / fn
            try:
                if fp.stat().st_size > _ANCHOR_MAX_BYTES:
                    continue
                text = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if rx.search(text):
                return True
    return False


def anchor_orphaned(root: Path, anchor: str) -> bool:
    """A memory is orphaned when its anchor resolves to nothing in the tree.

    Public (not `_`-prefixed): `report.py` reuses this to cross orphan status
    against access_count — see its "stale but active" section."""
    if anchor.startswith("grep:"):
        try:
            rx = re.compile(anchor[len("grep:"):])
        except re.error:
            return False  # a broken regex isn't an orphan — not this check's job
        return not _grep_hit(root, rx)
    try:
        return not any(root.glob(anchor))
    except (ValueError, NotImplementedError):
        # Path.glob rejects non-relative patterns; agents do save absolute
        # anchors, so resolve those with stdlib glob instead of crashing doctor
        return not _glob.glob(anchor)


def _check_anchors(root: Path, conn) -> Check:
    rows = mem.anchored(conn)
    if not rows:
        return Check("anchors", OK, "no anchored memories")
    orphans = [r for r in rows if anchor_orphaned(root, r["anchor"])]
    if orphans:
        sample = ", ".join(f"#{r['id']} ({r['anchor']})" for r in orphans[:3])
        return Check("anchors", WARN,
                     f"{len(orphans)}/{len(rows)} anchored memory(ies) orphaned: {sample}")
    return Check("anchors", OK, f"{len(rows)} anchored memory(ies) resolve")


def _check_rules(root: Path) -> Check:
    problems = rules_mod.validate_rules(root)
    if problems:
        return Check("rules.yaml", FAIL, "; ".join(problems)[:160])
    return Check("rules.yaml", OK, "valid")


def _check_user_store() -> Check:
    """The global ~/.memguard store: integrity + how much it holds."""
    path = db.user_db_path()
    if not path.exists():
        return Check("user store", SKIP, "no ~/.memguard yet (add with --scope user)")
    try:
        conn = db.connect(path)
        row = conn.execute("PRAGMA quick_check").fetchone()
        st = mem.stats(conn)
        conn.close()
    except Exception as exc:  # noqa: BLE001 - report any corruption as a check failure
        return Check("user store", FAIL, f"cannot open {path}: {exc}")
    if row and row[0] != "ok":
        return Check("user store", FAIL, f"integrity: {row[0]}")
    return Check("user store", OK,
                 f"{st['total']} memories in ~/.memguard ({st['embedded']} embedded)")


# WP: capability matrix (memory #25) - the architecture wires a different
# guarantee tier per client (hook-enforced rules + automatic recall, vs. MCP
# tools the model must remember to call itself); this makes that explicit
# instead of letting a client silently degrade to less than the user assumes.
# (client label, mcp check name, hook check name or None, description when full)
_CAPABILITY_ROWS = [
    ("Claude Code", "claude mcp", "claude hooks",
     "full: rule enforcement + automatic recall"),
    ("Kimi Code", "kimi mcp", "kimi hooks",
     "full: rule enforcement + automatic recall "
     "(session-start rides the first prompt, not a native hook)"),
    ("Codex CLI", "codex mcp", None,
     "index only: MCP via .codex/config.toml + AGENTS.md - rules.yaml is self-enforced, "
     "recall is manual memory_query"),
    ("Gemini CLI / Antigravity", "gemini mcp", None,
     "index only: no hook layer for this client - rules.yaml is self-enforced, "
     "recall is manual memory_query"),
    ("Cline", "cline mcp", None,
     "index only: no hook layer for this client - rules.yaml is self-enforced, "
     "recall is manual memory_query"),
]


def capability_matrix(checks: list[Check]) -> str:
    """Per-client guarantee tier, derived from the SAME check results `doctor`
    already computed - never re-probes, never claims a status the checks
    above don't already show. Absence of a hook layer for Gemini/Antigravity/
    Cline is an architectural fact (see bootstrap.py), not a misconfiguration -
    it's reported the same way regardless of how well-registered the MCP side is.
    """
    by_name = {c.name: c for c in checks}
    width = max(len(row[0]) for row in _CAPABILITY_ROWS)
    lines = ["Capability matrix (what each client actually gets):"]
    for client, mcp_name, hook_name, full_desc in _CAPABILITY_ROWS:
        mcp = by_name.get(mcp_name)
        if mcp is None or mcp.status == SKIP:
            desc = "not detected on this machine"
        elif mcp.status != OK:
            desc = f"MCP not registered - run `memguard doctor --fix` ({mcp_name}: {mcp.status})"
        elif hook_name is None:
            desc = full_desc
        else:
            hook = by_name.get(hook_name)
            if hook is not None and hook.status == OK:
                desc = full_desc
            else:
                status = hook.status if hook else "?"
                desc = (f"index only - hooks not working ({hook_name}: {status}), "
                       "run `memguard doctor --fix`")
        lines.append(f"  {client.ljust(width)}  {desc}")
    return "\n".join(lines)


def run_checks(root: Path, home: Path, cfg: dict, *, probe: bool = True) -> list[Check]:
    """Every diagnostic in fixed order. Opens (and closes) the DB internally."""
    checks = [_check_config(root), _check_env_key(cfg, probe=probe)]

    checks.append(_check_worktree(root))
    db_check, conn = _check_db(root)
    checks.append(db_check)
    if conn is not None:
        try:
            checks.append(_check_coverage(conn, cfg))
            checks.append(_check_anchors(root, conn))
            checks.append(_check_hook_heartbeat(conn))
            mcp_check = _check_mcp_version(conn)
            if mcp_check is not None:
                checks.append(mcp_check)
        finally:
            conn.close()

    checks.append(_check_project_mcp(root, "claude mcp", ".mcp.json"))
    checks.append(_check_project_mcp(root, "gemini mcp", ".gemini/settings.json"))
    checks.append(_check_kimi_mcp(root))
    checks.append(_check_codex_mcp(root))
    foreign_check = _check_foreign_mcp(root)
    if foreign_check is not None:
        checks.append(foreign_check)
    checks.append(_check_global_mcp("cline mcp", bootstrap._cline_settings_paths(home)))
    checks.append(_check_global_mcp("antigravity mcp", bootstrap._antigravity_mcp_paths(home)))
    checks.append(_check_kimi_hooks(home))
    checks.append(_check_hooks(root))
    checks.append(_check_hook_matchers(root, home))
    checks.append(_check_hook_python(root, probe=probe))
    checks.append(_check_hook_latency(root, probe=probe))
    checks.append(_check_git_hooks(root))
    checks.append(_check_rules(root))
    checks.append(_check_user_store())
    return checks


def apply_fixes(root: Path, home: Path, echo: Callable[[str], None]) -> None:
    """Re-run init's idempotent merges - repairs every `fixable` registration/hook."""
    merge_stray_worktree_db(root, echo)
    bootstrap._merge_mcp_json(root, echo)
    bootstrap._merge_claude_settings(root, echo)
    bootstrap._merge_gemini_settings(root, echo)
    bootstrap._merge_kimi_mcp_json(root, echo)
    bootstrap._merge_codex_config(root, echo)
    bootstrap._merge_cline_settings(home, echo)
    bootstrap._merge_antigravity_settings(home, echo)
    bootstrap._merge_kimi_hooks(home, echo)
    bootstrap.refresh_git_hooks(root, echo)
