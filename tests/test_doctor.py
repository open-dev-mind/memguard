"""Doctor: each known silent failure must surface as a FAIL/WARN, and --fix
must repair every registration it can. No network — the embedding probe is
skipped (probe=False) unless a test drives the provider explicitly."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from memguard import bootstrap, db, doctor
from memguard.cli import cli
from memguard.config import load_config


def _status(checks, name):
    return next(c for c in checks if c.name == name).status


def _wired(tmp_path):
    """A fully wired project + isolated home; returns (root, home)."""
    home = tmp_path / "home"
    bootstrap.init_project(tmp_path, lambda *_: None, home=home)
    return tmp_path, home


# --- happy path ------------------------------------------------------------ #

def test_clean_project_is_all_ok_or_skip(root, tmp_path, monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    r, home = _wired(root)
    checks = doctor.run_checks(r, home, load_config(), probe=False)
    assert not [c for c in checks if c.status == doctor.FAIL]
    assert _status(checks, "claude mcp") == doctor.OK
    assert _status(checks, "claude hooks") == doctor.OK


# --- the five silent failures --------------------------------------------- #

def test_unparseable_config_is_a_fail(root, tmp_path):
    r, home = _wired(root)
    (r / db.DIR_NAME / "config.yaml").write_text("embedding: {\n", encoding="utf-8")
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "config.yaml") \
        == doctor.FAIL


def test_missing_key_downgrades_to_warn(root, tmp_path, monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    r, home = _wired(root)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "embedding key") \
        == doctor.WARN


def test_bad_key_probe_is_a_fail(root, tmp_path, monkeypatch):
    """A 401/410 (dead key or EOL model) surfaces here, not silently as FTS-only."""
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-bad")

    def _boom(*_a, **_k):
        raise doctor.EmbedError("HTTP 410: model retired")

    monkeypatch.setattr(doctor, "embed_texts", _boom)

    class _P:  # the hook-python probe stays mocked: no real subprocess in tests
        returncode = 0

    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **k: _P())
    r, home = _wired(root)
    checks = doctor.run_checks(r, home, load_config(), probe=True)
    key = next(c for c in checks if c.name == "embedding key")
    assert key.status == doctor.FAIL and "410" in key.detail


def test_unregistered_project_mcp_is_a_fail(root, tmp_path):
    r, home = _wired(root)
    (r / ".mcp.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "claude mcp") \
        == doctor.FAIL


def test_detected_cline_without_registration_is_a_fail(root, tmp_path):
    r, home = _wired(root)
    # simulate a Cline 4.x install whose settings never got the server
    settings = home / ".cline" / "data" / "settings" / "cline_mcp_settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "cline mcp") \
        == doctor.FAIL


def test_missing_hooks_is_a_fail(root, tmp_path):
    r, home = _wired(root)
    (r / ".claude" / "settings.json").write_text(json.dumps({"hooks": {}}), encoding="utf-8")
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "claude hooks") \
        == doctor.FAIL


# --- --fix repairs registrations ------------------------------------------ #

def test_fix_reregisters_project_mcp(root, tmp_path):
    r, home = _wired(root)
    (r / ".mcp.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    doctor.apply_fixes(r, home, lambda *_: None)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "claude mcp") \
        == doctor.OK


# --- git hooks drift (consult #58 backlog item 2) --------------------------- #

def test_git_hooks_skip_without_git_repo(root, tmp_path):
    r, home = _wired(root)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "git hooks") \
        == doctor.SKIP


def test_git_hooks_ok_after_init_in_git_repo(root, tmp_path):
    (root / ".git" / "hooks").mkdir(parents=True)
    r, home = _wired(root)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "git hooks") \
        == doctor.OK


def test_git_hooks_drift_warns_and_fix_repairs(root, tmp_path):
    (root / ".git" / "hooks").mkdir(parents=True)
    r, home = _wired(root)
    path = r / ".git" / "hooks" / "pre-commit"
    path.write_text(path.read_text(encoding="utf-8").replace("git-hook", "git-hook-OLD"),
                    encoding="utf-8")
    checks = doctor.run_checks(r, home, load_config(), probe=False)
    c = next(c for c in checks if c.name == "git hooks")
    assert c.status == doctor.WARN and "outdated" in c.detail and c.fixable
    doctor.apply_fixes(r, home, lambda *_: None)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "git hooks") \
        == doctor.OK


def test_git_hooks_foreign_warns_but_is_not_fixable(root, tmp_path):
    (root / ".git" / "hooks").mkdir(parents=True)
    r, home = _wired(root)
    # both shims already installed current by init; overwrite just one with a
    # foreign hook so it's the ONLY thing wrong (no missing/stale mixed in)
    (r / ".git" / "hooks" / "pre-push").write_text("#!/bin/sh\nmy own\n", encoding="utf-8")
    checks = doctor.run_checks(r, home, load_config(), probe=False)
    c = next(c for c in checks if c.name == "git hooks")
    assert c.status == doctor.WARN and "foreign" in c.detail and not c.fixable


# --- hook heartbeat (consult #58 backlog item 2) ----------------------------- #

def test_hook_heartbeat_warns_before_any_real_session(root, tmp_path):
    r, home = _wired(root)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "hook heartbeat") \
        == doctor.WARN


def test_hook_heartbeat_ok_after_a_real_hook_call(root, tmp_path):
    from memguard.hooks import handle_hook  # noqa: PLC0415

    r, home = _wired(root)
    handle_hook("session-start", {"cwd": str(r)})
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "hook heartbeat") \
        == doctor.OK


# --- Kimi Code checks ------------------------------------------------------- #

def test_kimi_mcp_warn_when_unregistered_and_fix_repairs(root, tmp_path):
    r, home = _wired(root)
    (r / ".kimi-code" / "mcp.json").write_text(json.dumps({"mcpServers": {}}),
                                               encoding="utf-8")
    checks = doctor.run_checks(r, home, load_config(), probe=False)
    assert _status(checks, "kimi mcp") == doctor.WARN
    doctor.apply_fixes(r, home, lambda *_: None)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "kimi mcp") \
        == doctor.OK


def test_codex_mcp_warn_when_unregistered_and_fix_repairs(root, tmp_path):
    r, home = _wired(root)
    cfg = r / ".codex" / "config.toml"
    cfg.write_text('model = "gpt-5-codex"\n', encoding="utf-8")
    checks = doctor.run_checks(r, home, load_config(), probe=False)
    assert _status(checks, "codex mcp") == doctor.WARN
    doctor.apply_fixes(r, home, lambda *_: None)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False), "codex mcp") \
        == doctor.OK
    assert 'model = "gpt-5-codex"' in cfg.read_text(encoding="utf-8")


def test_kimi_hooks_skip_when_not_detected(root, tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _x: None)
    r, home = _wired(root)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False),
                   "kimi hooks") == doctor.SKIP


def test_kimi_hooks_warn_when_detected_unregistered_and_fix_appends(root, tmp_path,
                                                                    monkeypatch):
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _x: None)
    r, home = _wired(root)  # init skips the hooks — Kimi "not installed" yet
    cfg = home / ".kimi-code" / "config.toml"
    cfg.parent.mkdir(parents=True)  # Kimi installed later, config never hooked
    cfg.write_text('theme = "dark"\n', encoding="utf-8")
    checks = doctor.run_checks(r, home, load_config(), probe=False)
    assert _status(checks, "kimi hooks") == doctor.WARN
    doctor.apply_fixes(r, home, lambda *_: None)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False),
                   "kimi hooks") == doctor.OK
    assert 'theme = "dark"' in cfg.read_text(encoding="utf-8")


def test_kimi_stale_hook_matcher_warns_and_fix_repairs(root, tmp_path):
    r, home = _wired(root)
    cfg = home / ".kimi-code" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    bootstrap._merge_kimi_hooks(home, lambda *_: None)
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace(
            bootstrap.HOOK_DEFS["PostToolUse"]["matcher"],
            "Edit|Write|MultiEdit|NotebookEdit",
        ),
        encoding="utf-8",
    )
    checks = doctor.run_checks(r, home, load_config(), probe=False)
    c = next(c for c in checks if c.name == "hook matchers")
    assert c.status == doctor.WARN and "kimi:PostToolUse" in c.detail and c.fixable
    doctor.apply_fixes(r, home, lambda *_: None)
    assert _status(doctor.run_checks(r, home, load_config(), probe=False),
                   "hook matchers") == doctor.OK


# --- CLI surface ----------------------------------------------------------- #

def test_user_store_skip_when_absent(root):
    assert doctor._check_user_store().status == doctor.SKIP


def test_user_store_ok_when_present(root):
    from memguard import memory as mem
    from memguard import scopes
    uc = scopes.write_conn(None, "user")
    mem.add_memory(uc, "a personal preference", embed=False)
    uc.close()
    check = doctor._check_user_store()
    assert check.status == doctor.OK and "1 memories" in check.detail


def test_doctor_cli_exit_code_and_no_probe(root, monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    # default home == the autouse fake home, so init and doctor agree on it
    bootstrap.init_project(root, lambda *_: None)
    r = CliRunner().invoke(cli, ["doctor", "--no-probe"], catch_exceptions=False)
    assert r.exit_code == 0
    assert "[ OK ]" in r.output


# --- hook python probe: does the registered interpreter actually run memguard? ---

def test_hook_python_probe_ok_when_interpreter_runs_memguard(root, tmp_path, monkeypatch):
    r, _home = _wired(root)

    class _P:
        returncode = 0

    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **k: _P())
    check = doctor._check_hook_python(r, probe=True)
    assert check.status == doctor.OK


def test_hook_python_probe_warns_when_interpreter_cannot_run_memguard(root, tmp_path,
                                                                      monkeypatch):
    r, _home = _wired(root)

    class _P:
        returncode = 1

    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **k: _P())
    check = doctor._check_hook_python(r, probe=True)
    assert check.status == doctor.WARN and "memguard" in check.detail


def test_hook_python_probe_skipped_with_no_probe(root, tmp_path, monkeypatch):
    r, _home = _wired(root)
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))
    assert doctor._check_hook_python(r, probe=False).status == doctor.SKIP


def test_registered_hook_exe_strips_quotes(root):
    (root / ".claude").mkdir(exist_ok=True)
    (root / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "*", "hooks": [{"type": "command", "command":
            '"C:\\Program Files\\Python312\\python.exe" -m memguard hook pre-tool-use'}]}]}}),
        encoding="utf-8")
    assert doctor._registered_hook_exe(root) == "C:\\Program Files\\Python312\\python.exe"


def test_doctor_does_not_create_missing_db(root, tmp_path):
    r, home = _wired(root)
    (r / db.DIR_NAME / db.DB_NAME).unlink()
    checks = doctor.run_checks(r, home, load_config(), probe=False)
    assert _status(checks, "database") == doctor.FAIL
    assert not (r / db.DIR_NAME / db.DB_NAME).exists()


def test_hook_latency_measured_and_ok(root, tmp_path, monkeypatch):
    r, _home = _wired(root)

    class _P:
        returncode = 0

    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **k: _P())
    check = doctor._check_hook_latency(r, probe=True)
    assert check.status == doctor.OK and "ms per hook call" in check.detail


def test_hook_latency_skipped_without_probe(root, tmp_path):
    r, _home = _wired(root)
    assert doctor._check_hook_latency(r, probe=False).status == doctor.SKIP


# --- capability matrix (memory #25) ----------------------------------------- #

def test_capability_matrix_full_tier_when_wired(root, tmp_path):
    r, home = _wired(root)
    checks = doctor.run_checks(r, home, load_config(), probe=False)
    matrix = doctor.capability_matrix(checks)
    assert "Claude Code" in matrix and "full: rule enforcement" in matrix
    assert "Kimi Code" in matrix
    codex_line = next(ln for ln in matrix.splitlines() if "Codex CLI" in ln)
    assert "index only" in codex_line
    gemini_line = next(ln for ln in matrix.splitlines() if "Gemini" in ln)
    assert "index only" in gemini_line
    cline_line = next(ln for ln in matrix.splitlines() if "Cline" in ln)
    assert "index only" in cline_line or "not detected" in cline_line


def test_capability_matrix_degrades_when_hooks_broken():
    checks = [
        doctor.Check("claude mcp", doctor.OK, "ok"),
        doctor.Check("claude hooks", doctor.FAIL, "missing"),
        doctor.Check("kimi mcp", doctor.SKIP, "not detected"),
        doctor.Check("kimi hooks", doctor.SKIP, "not detected"),
        doctor.Check("gemini mcp", doctor.OK, "ok"),
        doctor.Check("cline mcp", doctor.SKIP, "not detected"),
    ]
    matrix = doctor.capability_matrix(checks)
    lines = matrix.splitlines()
    claude_line = next(ln for ln in lines if "Claude Code" in ln)
    assert "index only" in claude_line and "hooks not working" in claude_line
    kimi_line = next(ln for ln in lines if "Kimi Code" in ln)
    assert "not detected" in kimi_line
    gemini_line = next(ln for ln in lines if "Gemini" in ln)
    assert "index only" in gemini_line
    cline_line = next(ln for ln in lines if "Cline" in ln)
    assert "not detected" in cline_line


def test_doctor_cli_prints_capability_matrix(root):
    r, _home = _wired(root)
    result = CliRunner().invoke(cli, ["doctor", "--no-probe"])
    assert "Capability matrix" in result.output and "Claude Code" in result.output


def test_init_cli_prints_capability_matrix(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "fake-home")
    result = CliRunner().invoke(cli, ["init", str(tmp_path)])
    assert result.exit_code == 0
    assert "Capability matrix" in result.output


def test_mcp_version_drift_is_reported(root, conn):
    """The trap this exists for: an old server drops unknown arguments
    silently, so a new field looks accepted and stores NULL."""
    conn.execute("INSERT INTO hook_heartbeat (event, client, version) "
                 "VALUES ('mcp', 'claude-code', '0.0.1-old')")
    conn.commit()
    check = doctor._check_mcp_version(conn)
    assert check.status == doctor.WARN
    assert "0.0.1-old" in check.detail and "restart" in check.detail


def test_mcp_version_check_is_silent_before_any_handshake(root, conn):
    assert doctor._check_mcp_version(conn) is None


def test_foreign_mcp_warns_on_inline_secret_and_unpinned_npx(root, tmp_path):
    r, home = _wired(root)
    assert doctor._check_foreign_mcp(r) is None  # silent when only memguard is present
    (r / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "memguard": {"command": "python", "args": ["-m", "memguard", "serve"]},
        "leaky": {"command": "npx", "args": ["-y", "some-mcp-pkg"],
                  "env": {"API_KEY": "nvapi-abc123def456ghi789jkl012mno345"}},
    }}), encoding="utf-8")
    check = doctor._check_foreign_mcp(r)
    assert check is not None and check.status == doctor.WARN
    assert "inline secret in env" in check.detail
    assert "unpinned `npx` package some-mcp-pkg" in check.detail

    (r / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "memguard": {"command": "python", "args": ["-m", "memguard", "serve"]},
        "pinned": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-fs@1.0.0"]},
    }}), encoding="utf-8")
    ok_check = doctor._check_foreign_mcp(r)
    assert ok_check is not None and ok_check.status == doctor.OK


def _foreign(root, **server):
    r, _home = _wired(root)
    (r / ".mcp.json").write_text(json.dumps({"mcpServers": {"x": server}}), encoding="utf-8")
    return doctor._check_foreign_mcp(r)


def test_foreign_mcp_server_arguments_are_not_mistaken_for_packages(root, tmp_path):
    check = _foreign(root, command="npx",
                     args=["-y", "@modelcontextprotocol/server-fs@1.0.0", "/srv/data", "docs"])
    assert check.status == doctor.OK


def test_foreign_mcp_covers_uvx_package_flags_and_secrets_in_args(root, tmp_path):
    assert "unpinned `uvx` package mcp-server-git" in _foreign(
        root, command="uvx", args=["mcp-server-git", "--repository", "."]).detail
    assert _foreign(root, command="uvx", args=["mcp-server-git==2025.1.14"]).status == doctor.OK
    assert "unpinned `uvx` package some-tool" in _foreign(
        root, command="uvx", args=["--from", "some-tool", "serve"]).detail
    assert "unpinned `npx` package @scope/pkg" in _foreign(
        root, command="C:\\nodejs\\npx.cmd", args=["@scope/pkg"]).detail
    assert "inline secret in args" in _foreign(
        root, command="node", args=["server.js", "--token",
                                    "nvapi-abc123def456ghi789jkl012mno345"]).detail
    assert _foreign(root, command="node", args=["server.js"],
                    env={"API_KEY": "${MY_API_KEY}"}).status == doctor.OK
