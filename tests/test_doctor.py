"""Doctor: each known silent failure must surface as a FAIL/WARN, and --fix
must repair every registration it can. No network — the embedding probe is
skipped (probe=False) unless a test drives the provider explicitly."""

from __future__ import annotations

import json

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
