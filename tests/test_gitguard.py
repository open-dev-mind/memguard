"""Git-native enforcement: protect_branch via .git/hooks shims."""

from __future__ import annotations

import subprocess

from memguard import bootstrap, gitguard, rules


def _enable_protect_branch(root, branches=("main", "master")):
    rules.rules_path(root).write_text(
        "rules:\n  - id: no-commits-on-main\n    type: protect_branch\n"
        f"    branches: [{', '.join(branches)}]\n",
        encoding="utf-8")


def test_disabled_rule_allows_everything(root):
    rules.rules_path(root).write_text(
        "rules:\n  - id: x\n    type: protect_branch\n    enabled: false\n"
        "    branches: [main]\n", encoding="utf-8")
    assert gitguard.check_git_hook(root, "pre-commit") is None
    assert gitguard.check_git_hook(root, "pre-push",
                                   "refs/heads/main abc refs/heads/main def") is None


def test_pre_commit_blocks_protected_branch(root, monkeypatch):
    _enable_protect_branch(root)
    monkeypatch.setattr(gitguard, "_current_branch", lambda _r: "main")
    reason = gitguard.check_git_hook(root, "pre-commit")
    assert reason and "protect_branch" in reason and "main" in reason


def test_pre_commit_allows_feature_branch(root, monkeypatch):
    _enable_protect_branch(root)
    monkeypatch.setattr(gitguard, "_current_branch", lambda _r: "feat/x")
    assert gitguard.check_git_hook(root, "pre-commit") is None


def test_pre_push_blocks_only_protected_ref(root):
    _enable_protect_branch(root)
    allow = "refs/heads/feat/x sha1 refs/heads/feat/x sha2"
    deny = "refs/heads/feat/x sha1 refs/heads/main sha2"
    assert gitguard.check_git_hook(root, "pre-push", allow) is None
    reason = gitguard.check_git_hook(root, "pre-push", deny)
    assert reason and "main" in reason


def test_git_detection_failure_fails_open(root, monkeypatch):
    _enable_protect_branch(root)
    monkeypatch.setattr(gitguard.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("no git")))
    assert gitguard.check_git_hook(root, "pre-commit") is None


# --- installer -------------------------------------------------------------- #

def _init(tmp_path):
    msgs: list[str] = []
    bootstrap.init_project(tmp_path, msgs.append, home=tmp_path / "home")
    return msgs


def test_init_installs_shims_in_git_repo(tmp_path):
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    _init(tmp_path)
    for hook in gitguard.GIT_HOOKS:
        text = (tmp_path / ".git" / "hooks" / hook).read_text(encoding="utf-8")
        assert bootstrap.GIT_HOOK_MARKER in text and text.startswith("#!/bin/sh")


def test_init_never_overwrites_foreign_hook(tmp_path):
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    (tmp_path / ".git" / "hooks" / "pre-push").write_text("#!/bin/sh\nmy own\n",
                                                          encoding="utf-8")
    msgs = _init(tmp_path)
    assert (tmp_path / ".git" / "hooks" / "pre-push").read_text(
        encoding="utf-8") == "#!/bin/sh\nmy own\n"
    assert any("skip" in m and "pre-push" in m for m in msgs)
    # our own shim is idempotent
    _init(tmp_path)
    assert sum("keep" in m and "pre-commit" in m for m in _init(tmp_path)) == 1


def test_init_skips_outside_git_repo(tmp_path):
    msgs = _init(tmp_path)
    assert any("skip" in m and "git hooks" in m for m in msgs)


def test_refresh_rewrites_drifted_shim(tmp_path):
    """`_install_git_hooks` only ever writes a MISSING shim; a shim whose
    content already drifted from the current template used to stay stale
    forever (consult #58 backlog item 2 - the exact gap `refresh_git_hooks`
    closes)."""
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    _init(tmp_path)
    path = tmp_path / ".git" / "hooks" / "pre-commit"
    path.write_text(path.read_text(encoding="utf-8").replace("git-hook", "git-hook-OLD"),
                    encoding="utf-8")
    msgs: list[str] = []
    bootstrap.refresh_git_hooks(tmp_path, msgs.append)
    assert any("refresh" in m and "pre-commit" in m for m in msgs)
    assert bootstrap.GIT_HOOK_MARKER in path.read_text(encoding="utf-8")
    assert "git-hook-OLD" not in path.read_text(encoding="utf-8")


def test_refresh_never_touches_foreign_hook(tmp_path):
    hooks_dir = tmp_path / ".git" / "hooks"
    hooks_dir.mkdir(parents=True)
    for hook in gitguard.GIT_HOOKS:
        (hooks_dir / hook).write_text("#!/bin/sh\nmy own\n", encoding="utf-8")
    msgs: list[str] = []
    bootstrap.refresh_git_hooks(tmp_path, msgs.append)
    assert not msgs
    for hook in gitguard.GIT_HOOKS:
        assert (hooks_dir / hook).read_text(encoding="utf-8") == "#!/bin/sh\nmy own\n"


def test_refresh_is_a_noop_when_current(tmp_path):
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    _init(tmp_path)
    msgs: list[str] = []
    bootstrap.refresh_git_hooks(tmp_path, msgs.append)
    assert not msgs


def test_shim_blocks_via_real_subprocess(tmp_path, monkeypatch):
    """End to end: the CLI entrypoint exits 1 with the reason on stderr."""
    import os
    import sys

    (tmp_path / ".memguard").mkdir()
    _enable_protect_branch(tmp_path)
    env = {**os.environ, "MEMGUARD_ROOT": str(tmp_path)}
    stdin = b"refs/heads/x sha1 refs/heads/main sha2"
    proc = subprocess.run([sys.executable, "-m", "memguard", "git-hook", "pre-push"],
                          input=stdin, capture_output=True, cwd=tmp_path, env=env,
                          timeout=60)
    assert proc.returncode == 1
    assert b"protect_branch" in proc.stderr
