"""Worktree-aware root resolution — the silent-amnesia fix.

A linked worktree carries the committed `.memguard/` (config, rules) but not
the gitignored DB; before the redirect, find_root treated it as a project
root and connect() planted a fresh empty store there — one that
`git worktree remove` then destroyed. Fixtures are generated with real git,
so the `.git` file / `commondir` layout is exactly what git produces.
"""

from __future__ import annotations

import subprocess

import pytest

from memguard import bootstrap, db, doctor


def _git(*args: str, cwd) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    """(main, wt): a checkout with committed `.memguard/` and a linked worktree."""
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    main = tmp_path / "main"
    (main / db.DIR_NAME).mkdir(parents=True)
    (main / db.DIR_NAME / "config.yaml").write_text("{}\n", encoding="utf-8")
    (main / ".gitignore").write_text(".memguard/memory.db\n", encoding="utf-8")
    _git("init", "-b", "main", cwd=main)
    _git("config", "user.email", "t@example.com", cwd=main)
    _git("config", "user.name", "t", cwd=main)
    _git("add", "-A", cwd=main)
    _git("commit", "-m", "init", "--no-gpg-sign", cwd=main)
    wt = tmp_path / "wt"
    _git("worktree", "add", "--detach", str(wt), cwd=main)
    return main, wt


def test_find_root_redirects_worktree_to_main(repo):
    main, wt = repo
    assert db.find_root(wt) == main
    assert db.find_root(wt / "sub") is None or db.find_root(wt) == main
    # and no stray store appeared in the worktree as a side effect
    assert not (wt / db.DIR_NAME / db.DB_NAME).exists()


def test_find_root_raw_returns_candidate(repo):
    main, wt = repo
    assert db.find_root(wt, redirect=False) == wt


def test_main_checkout_unaffected(repo):
    main, _ = repo
    assert db.find_root(main) == main


def test_env_override_goes_through_redirect(repo, monkeypatch):
    main, wt = repo
    monkeypatch.setenv("MEMGUARD_ROOT", str(wt))
    assert db.find_root() == main


def test_standalone_marker_suppresses_redirect(repo):
    main, wt = repo
    (wt / db.DIR_NAME / db.STANDALONE_MARKER).touch()
    assert db.find_root(wt) == wt


def test_submodule_like_gitfile_is_not_redirected(tmp_path, monkeypatch):
    """`.git` file pointing at a modules dir (no commondir) = standalone root."""
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    modules = tmp_path / "super" / ".git" / "modules" / "sub"
    modules.mkdir(parents=True)
    (modules / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (modules / "config").write_text("[core]\n", encoding="utf-8")
    sub = tmp_path / "sub"
    (sub / db.DIR_NAME).mkdir(parents=True)
    (sub / ".git").write_text(f"gitdir: {modules}\n", encoding="utf-8")
    assert db.resolve_worktree(sub) == sub
    assert db.find_root(sub) == sub


def test_stale_worktree_raises_actionable_error(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    broken = tmp_path / "broken"
    (broken / db.DIR_NAME).mkdir(parents=True)
    (broken / ".git").write_text(
        f"gitdir: {tmp_path / 'gone' / '.git' / 'worktrees' / 'x'}\n",
        encoding="utf-8")
    with pytest.raises(db.WorktreeError, match="worktree repair"):
        db.find_root(broken)


def test_worktree_of_main_without_memguard_errors(tmp_path, monkeypatch):
    """Branch adds MemGuard, main checkout has none: guidance, no silent store."""
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    main = tmp_path / "plain"
    main.mkdir()
    _git("init", "-b", "main", cwd=main)
    _git("config", "user.email", "t@example.com", cwd=main)
    _git("config", "user.name", "t", cwd=main)
    (main / "readme.txt").write_text("x", encoding="utf-8")
    _git("add", "-A", cwd=main)
    _git("commit", "-m", "init", "--no-gpg-sign", cwd=main)
    wt = tmp_path / "plain-wt"
    _git("worktree", "add", "--detach", str(wt), cwd=main)
    (wt / db.DIR_NAME).mkdir()
    with pytest.raises(db.WorktreeError, match="memguard init"):
        db.find_root(wt)


def test_connect_refuses_to_create_in_worktree(repo):
    main, wt = repo
    with pytest.raises(db.WorktreeError, match="refusing to create"):
        db.connect(wt / db.DIR_NAME / db.DB_NAME)
    # the marker turns the refusal off — deliberately separate store
    (wt / db.DIR_NAME / db.STANDALONE_MARKER).touch()
    conn = db.connect(wt / db.DIR_NAME / db.DB_NAME)
    conn.close()


def test_connect_still_creates_on_fresh_clone_layout(tmp_path, monkeypatch):
    """`.git` as a directory (regular clone): creation must keep working."""
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    clone = tmp_path / "clone"
    (clone / db.DIR_NAME).mkdir(parents=True)
    (clone / ".git").mkdir()
    conn = db.connect(clone / db.DIR_NAME / db.DB_NAME)
    conn.close()
    assert (clone / db.DIR_NAME / db.DB_NAME).exists()


def test_init_refuses_in_worktree(repo):
    main, wt = repo
    with pytest.raises(db.WorktreeError, match="memguard init"):
        bootstrap.init_project(wt, lambda _line: None)


def test_doctor_flags_and_merges_stray_db(repo, monkeypatch):
    """Pre-redirect stray DB: FAIL in the check, folded into main by --fix."""
    main, wt = repo
    # plant the stray the way the old buggy code did (marker bypasses the guard)
    marker = wt / db.DIR_NAME / db.STANDALONE_MARKER
    marker.touch()
    stray = db.connect(wt / db.DIR_NAME / db.DB_NAME)
    stray.execute("INSERT INTO memories (type, content) VALUES ('decision', 'stray fact')")
    stray.execute("INSERT INTO memories (type, content) VALUES ('decision', 'shared fact')")
    stray.commit()
    stray.close()
    marker.unlink()

    mconn = db.connect(main / db.DIR_NAME / db.DB_NAME)
    mconn.execute("INSERT INTO memories (type, content) VALUES ('decision', 'shared fact')")
    mconn.commit()
    mconn.close()

    monkeypatch.chdir(wt)
    check = doctor._check_worktree(main)
    assert check.status == doctor.FAIL and check.fixable

    lines: list[str] = []
    doctor.merge_stray_worktree_db(main, lines.append)
    assert any("1 copied" in ln and "1 already in main" in ln for ln in lines)
    assert not (wt / db.DIR_NAME / db.DB_NAME).exists()  # parked as .bak

    mconn = db.connect(main / db.DIR_NAME / db.DB_NAME, create=False)
    try:
        rows = {r["content"] for r in mconn.execute("SELECT content FROM memories")}
    finally:
        mconn.close()
    assert rows == {"stray fact", "shared fact"}

    monkeypatch.chdir(main)
    assert doctor._check_worktree(main).status == doctor.OK


def test_doctor_clean_worktree_is_ok(repo, monkeypatch):
    main, wt = repo
    monkeypatch.chdir(wt)
    check = doctor._check_worktree(main)
    assert check.status == doctor.OK and "main store" in check.detail
