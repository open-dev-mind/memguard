"""Git-native enforcement: protect_branch works even outside AI CLIs.

CLI hooks only fire inside the AI tool that registered them; git hooks fire
for every `git commit`/`git push` on the machine — a side terminal, a hookless
CLI, a script. `memguard init` installs thin shims into `.git/hooks/` that
call back here; the rules stay in `rules.yaml`, this module only evaluates
the enabled `protect_branch` rule. Fail-open on anything unexpected: a broken
guard must never lock the human out of their own repo.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional

from memguard.rules import load_rules

GIT_HOOKS = ("pre-commit", "pre-push")


def _protected_branches(root: Path) -> list[str]:
    for r in load_rules(root):
        if r.type == "protect_branch" and r.enabled:
            return [str(b) for b in (r.data.get("branches") or [])]
    return []


def _current_branch(root: Path) -> Optional[str]:
    try:
        proc = subprocess.run(["git", "symbolic-ref", "--short", "-q", "HEAD"],
                              capture_output=True, cwd=root, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    out = proc.stdout.decode("utf-8", "replace").strip()
    return out or None


def check_git_hook(root: Path, hook: str, stdin_text: str = "") -> Optional[str]:
    """Deny reason for this git event, or None to allow."""
    protected = _protected_branches(root)
    if not protected:
        return None
    if hook == "pre-commit":
        branch = _current_branch(root)
        if branch in protected:
            return (f"rule 'protect_branch': committing directly on '{branch}' is "
                    "blocked - create a feature branch (or disable the rule in "
                    ".memguard/rules.yaml)")
        return None
    if hook == "pre-push":
        # stdin: "<local ref> <local sha> <remote ref> <remote sha>" per line
        for line in stdin_text.splitlines():
            parts = line.split()
            if len(parts) == 4 and parts[2].startswith("refs/heads/"):
                branch = parts[2][len("refs/heads/"):]
                if branch in protected:
                    return (f"rule 'protect_branch': pushing to '{branch}' is "
                            "blocked - open a PR from a feature branch (or "
                            "disable the rule in .memguard/rules.yaml)")
        return None
    return None
