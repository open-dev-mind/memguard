"""Rules engine: declarative `.memguard/rules.yaml` evaluated deterministically.

This is the layer CLAUDE.md cannot give you: prompt rules are followed
~70-90% of the time and dissolve under context compaction; these run outside
the model entirely, so compliance is 100% by construction.

Rule types:
  block_paths          — deny Edit/Write on matching paths (secrets, generated dirs)
  block_commands       — deny shell commands matching any regex (force-push, rm -rf /)
  protect_branch       — deny `git commit/push` while on listed branches
  run_after_edit       — run a command (formatter) after edits to matching files
  require_before_stop  — a command must pass before the agent may end its turn
  protect_tests        — deny edits that rewrite existing tests (tests are the spec)
  confine_to_project   — deny edits to files outside the project directory
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from memguard.config import CONFIG_NAME
from memguard.db import DIR_NAME

RULES_NAME = "rules.yaml"
RULE_TYPES = {"block_paths", "block_commands", "protect_branch",
              "run_after_edit", "require_before_stop",
              "protect_tests", "confine_to_project"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}
_DEFAULT_TEST_MARKERS = ("def test", "func Test", "it(", "test(", "describe(")
_GIT_COMMIT_RE = re.compile(r"\bgit\b[^|;&]*\b(commit|push)\b")
_OUTPUT_TAIL = 800

# Every reason/note this module emits names its rule as `rule '<id>'`; this is
# the shared way to read that id back out (for firing logs / reporting).
_RULE_ID_RE = re.compile(r"rule '([^']+)'")


def rule_id_of(reason: str) -> Optional[str]:
    m = _RULE_ID_RE.search(reason or "")
    return m.group(1) if m else None


@dataclass
class Rule:
    id: str
    type: str
    enabled: bool = True
    data: dict = field(default_factory=dict)


def rules_path(root: Path) -> Path:
    return root / DIR_NAME / RULES_NAME


def load_rules(root: Optional[Path]) -> list[Rule]:
    """Parse rules.yaml; missing/broken file -> no rules (fail-open)."""
    if root is None:
        return []
    path = rules_path(root)
    if not path.exists():
        return []
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return []
    out: list[Rule] = []
    for raw in doc.get("rules") or []:
        if not isinstance(raw, dict) or "type" not in raw:
            continue
        data = {k: v for k, v in raw.items() if k not in ("id", "type", "enabled")}
        out.append(Rule(id=str(raw.get("id", raw["type"])), type=str(raw["type"]),
                        enabled=bool(raw.get("enabled", True)), data=data))
    return out


def validate_rules(root: Path) -> list[str]:
    """Human-readable problems in rules.yaml (unknown types, missing params)."""
    problems: list[str] = []
    required = {
        "block_paths": "paths", "block_commands": "patterns", "protect_branch": "branches",
        "run_after_edit": "command", "require_before_stop": "command",
        "protect_tests": "paths",  # confine_to_project needs no params
    }
    for r in load_rules(root):
        if r.type not in RULE_TYPES:
            problems.append(f"{r.id}: unknown type '{r.type}'")
            continue
        req = required.get(r.type)
        if req and not r.data.get(req):
            problems.append(f"{r.id}: missing '{req}'")
        if r.type == "block_commands":
            for pat in r.data.get("patterns") or []:
                try:
                    re.compile(pat)
                except re.error as exc:
                    problems.append(f"{r.id}: bad regex {pat!r} ({exc})")
    return problems


# --------------------------------------------------------------------------- #
# matching helpers
# --------------------------------------------------------------------------- #

def _rel_posix(file_path: str, cwd: str) -> str:
    p = Path(file_path)
    try:
        return p.resolve().relative_to(Path(cwd).resolve()).as_posix()
    except (ValueError, OSError):
        return p.as_posix()


def _path_matches(file_path: str, patterns: list[str], cwd: str) -> Optional[str]:
    """A `**/` prefix is meant as "any depth, including the project root" —
    but fnmatch requires the pattern's literal '/' to appear in the target,
    so a root-level file (no '/' in its relative path) never matches
    "**/*.pem" even though the author's intent plainly covers it. Also try
    the pattern with that prefix stripped, so root-level files aren't
    silently unprotected (found by `memguard rules redteam`)."""
    rel = _rel_posix(file_path, cwd)
    name = Path(file_path).name
    for pat in patterns:
        candidates = [pat, pat[3:]] if pat.startswith("**/") else [pat]
        if rel == pat or any(fnmatch.fnmatch(rel, c) or fnmatch.fnmatch(name, c)
                             for c in candidates):
            return pat
    return None


def _git_branch(cwd: str) -> Optional[str]:
    try:
        proc = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                              cwd=cwd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


# --------------------------------------------------------------------------- #
# event evaluation
# --------------------------------------------------------------------------- #

def _outside_project(fp: str, boundary: str) -> bool:
    try:
        Path(fp).resolve().relative_to(Path(boundary).resolve())
        return False
    except (ValueError, OSError):
        return True


def _protect_tests_reason(rule: Rule, tool: str, tin: dict, fp: str, cwd: str) -> Optional[str]:
    if not _path_matches(fp, rule.data.get("paths") or [], cwd):
        return None
    markers = rule.data.get("markers") or _DEFAULT_TEST_MARKERS
    if tool == "Write":
        # a full-file Write over an existing test file rewrites tests wholesale
        try:
            exists = Path(fp).exists()
        except OSError:
            exists = False
        if exists:
            return (f"rule '{rule.id}': '{fp}' is an existing test file - tests are the "
                    "spec; add new tests instead of rewriting them, or ask first")
        return None
    olds = ([e.get("old_string") or "" for e in (tin.get("edits") or [])]
            if tool == "MultiEdit" else [tin.get("old_string") or ""])
    if any(mk in old for old in olds for mk in markers):
        return (f"rule '{rule.id}': this edit rewrites an existing test in '{fp}' - tests "
                "are the spec; if a test looks wrong, stop and ask instead of changing it")
    return None


SELF_PROTECT_RULE_ID = "memguard-self-protection"
CIRCUIT_BREAKER_RULE_ID = "memguard-circuit-breaker"


def _self_protection_reason(fp: str, root: Path) -> Optional[str]:
    """Built-in guard (code, not YAML — a YAML rule can't protect itself):
    rules.yaml/config.yaml are human-controlled; the agent may not edit them,
    or it could disable the whole rule layer and then do anything.
    Case-normalized so casing tricks don't slip past on Windows."""
    try:
        target = os.path.normcase(str(Path(fp).resolve()))
        base = os.path.normcase(str((root / DIR_NAME).resolve()))
    except OSError:
        return None
    for name in (RULES_NAME, CONFIG_NAME):
        if target == os.path.join(base, name):
            return (f"rule '{SELF_PROTECT_RULE_ID}': {DIR_NAME}/{name} is human-controlled "
                    f"- ask the user to change it (or set rules.allow_self_edit: true "
                    f"in {DIR_NAME}/{CONFIG_NAME})")
    return None


def check_pre_tool_use(rules: list[Rule], payload: dict,
                       root: Optional[Path] = None, *,
                       allow_self_edit: bool = False) -> Optional[str]:
    """Deny reason for this tool call, or None to allow."""
    tool = payload.get("tool_name") or ""
    tin = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or str(Path.cwd())
    boundary = str(root) if root is not None else cwd
    active = [r for r in rules if r.enabled]

    if tool in EDIT_TOOLS:
        fp = tin.get("file_path") or tin.get("notebook_path") or ""
        if fp:
            if root is not None and not allow_self_edit:
                reason = _self_protection_reason(fp, root)
                if reason:
                    return reason
            for r in active:
                if r.type == "block_paths":
                    hit = _path_matches(fp, r.data.get("paths") or [], cwd)
                    if hit:
                        return f"rule '{r.id}': editing '{fp}' is blocked (pattern '{hit}')"
                elif r.type == "confine_to_project" and _outside_project(fp, boundary):
                    return (f"rule '{r.id}': '{fp}' is outside the project directory "
                            f"({boundary}) - work only inside this project")
                elif r.type == "protect_tests":
                    reason = _protect_tests_reason(r, tool, tin, fp, cwd)
                    if reason:
                        return reason

    if tool in SHELL_TOOLS:
        cmd = tin.get("command") or ""
        for r in active:
            if r.type == "block_commands":
                for pat in r.data.get("patterns") or []:
                    try:
                        if re.search(pat, cmd):
                            return f"rule '{r.id}': command matches blocked pattern '{pat}'"
                    except re.error:
                        continue
            elif r.type == "protect_branch" and _GIT_COMMIT_RE.search(cmd):
                branch = _git_branch(cwd)
                if branch and branch in (r.data.get("branches") or []):
                    return (f"rule '{r.id}': commits/pushes on branch '{branch}' are blocked "
                            f"- create a feature branch first")
    return None


def _quote_for_shell(path: str) -> str:
    """Quote a path substituted into a shell=True command: an unquoted `&`
    (legal in Windows filenames) or space breaks out of the command line."""
    if os.name == "nt":
        return subprocess.list2cmdline([path])
    return shlex.quote(path)


def run_post_tool_use(rules: list[Rule], payload: dict) -> list[str]:
    """Run after-edit commands (formatters). Returns notes; never blocks."""
    tool = payload.get("tool_name") or ""
    if tool not in EDIT_TOOLS:
        return []
    tin = payload.get("tool_input") or {}
    fp = tin.get("file_path") or tin.get("notebook_path") or ""
    if not fp:
        return []
    cwd = payload.get("cwd") or str(Path.cwd())
    rel = _rel_posix(fp, cwd)
    name = Path(fp).name
    notes: list[str] = []
    for r in rules:
        if not r.enabled or r.type != "run_after_edit":
            continue
        glob = r.data.get("glob") or "*"
        if not (fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(name, glob)):
            continue
        cmd = str(r.data.get("command", "")).replace("{file}", _quote_for_shell(str(fp)))
        exe = (cmd.split() or [""])[0]
        if not exe or not shutil.which(exe):
            notes.append(f"rule '{r.id}': skipped ('{exe}' not found)")
            continue
        try:
            proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                                  timeout=120, shell=True)
        except subprocess.TimeoutExpired:
            notes.append(f"rule '{r.id}': timed out")
            continue
        if proc.returncode != 0:
            tail = ((proc.stdout or "") + (proc.stderr or ""))[-_OUTPUT_TAIL:]
            notes.append(f"rule '{r.id}': '{cmd}' failed:\n{tail}")
    return notes


def check_stop(rules: list[Rule], payload: dict) -> Optional[str]:
    """Reason to block the agent from stopping, or None. Loop-guarded."""
    if payload.get("stop_hook_active"):
        return None  # we already blocked once this turn — never loop forever
    cwd = payload.get("cwd") or str(Path.cwd())
    for r in rules:
        if not r.enabled or r.type != "require_before_stop":
            continue
        cmd = str(r.data.get("command", ""))
        exe = (cmd.split() or [""])[0]
        if not exe or not shutil.which(exe):
            continue  # tool not installed -> rule can't apply here
        try:
            proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                                  timeout=300, shell=True)
        except subprocess.TimeoutExpired:
            return f"rule '{r.id}': '{cmd}' timed out — investigate before finishing"
        if proc.returncode != 0:
            tail = ((proc.stdout or "") + (proc.stderr or ""))[-_OUTPUT_TAIL:]
            return (f"rule '{r.id}': '{cmd}' must pass before you finish. Output:\n{tail}")
    return None
