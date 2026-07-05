"""Bootstrap: idempotent init, non-destructive merges."""

from __future__ import annotations

import json

from memguard import bootstrap
from memguard.db import DIR_NAME


def _init(tmp_path):
    msgs: list[str] = []
    bootstrap.init_project(tmp_path, msgs.append)
    return msgs


def test_init_creates_everything(tmp_path):
    _init(tmp_path)
    assert (tmp_path / DIR_NAME / "memory.db").exists()
    assert (tmp_path / DIR_NAME / "config.yaml").exists()
    assert (tmp_path / DIR_NAME / "rules.yaml").exists()
    assert (tmp_path / ".mcp.json").exists()
    assert (tmp_path / ".claude" / "settings.json").exists()
    assert (tmp_path / ".gemini" / "settings.json").exists()
    assert (tmp_path / "CLAUDE.md").exists()
    assert (tmp_path / "GEMINI.md").exists()


def test_init_is_idempotent(tmp_path):
    _init(tmp_path)
    first = {p: p.read_text(encoding="utf-8")
             for p in [tmp_path / ".mcp.json", tmp_path / ".claude" / "settings.json",
                       tmp_path / ".gemini" / "settings.json",
                       tmp_path / "CLAUDE.md", tmp_path / "GEMINI.md",
                       tmp_path / ".gitignore"]}
    _init(tmp_path)
    for p, before in first.items():
        assert p.read_text(encoding="utf-8") == before


def test_mcp_json_merge_preserves_other_servers(tmp_path):
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    _init(tmp_path)
    data = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert set(data["mcpServers"]) == {"other", "memguard"}


def test_settings_merge_preserves_existing_hooks(tmp_path):
    existing = {"permissions": {"allow": ["Bash(ls:*)"]},
                "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                    {"type": "command", "command": "my-own-hook"}]}]}}
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps(existing),
                                                        encoding="utf-8")
    _init(tmp_path)
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert data["permissions"] == existing["permissions"]
    pre = data["hooks"]["PreToolUse"]
    commands = [h["command"] for e in pre for h in e["hooks"]]
    assert "my-own-hook" in commands
    assert any("memguard hook pre-tool-use" in c for c in commands)
    assert set(data["hooks"]) >= {"PreToolUse", "PostToolUse", "Stop",
                                  "SessionStart", "UserPromptSubmit"}


def test_claude_md_block_updates_between_markers(tmp_path):
    (tmp_path / "CLAUDE.md").write_text(
        f"# My project\n\nintro\n\n{bootstrap.MG_START}\nold block\n{bootstrap.MG_END}\n\ntail\n",
        encoding="utf-8")
    _init(tmp_path)
    text = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert "old block" not in text
    assert "intro" in text and "tail" in text
    assert text.count(bootstrap.MG_START) == 1


def test_gemini_settings_merge_preserves_other_servers(tmp_path):
    (tmp_path / ".gemini").mkdir()
    (tmp_path / ".gemini" / "settings.json").write_text(
        json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "x"}}}),
        encoding="utf-8")
    _init(tmp_path)
    data = json.loads((tmp_path / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert set(data["mcpServers"]) == {"other", "memguard"}


def test_gemini_md_block_appended_to_existing(tmp_path):
    (tmp_path / "GEMINI.md").write_text("# Project rules\n\nkeep me\n", encoding="utf-8")
    _init(tmp_path)
    text = (tmp_path / "GEMINI.md").read_text(encoding="utf-8")
    assert "keep me" in text
    assert bootstrap.MG_START in text
    assert "rules.yaml" in text  # manual enforcement instruction present


def test_existing_config_and_rules_never_overwritten(tmp_path):
    (tmp_path / DIR_NAME).mkdir()
    (tmp_path / DIR_NAME / "rules.yaml").write_text("rules: []\n", encoding="utf-8")
    _init(tmp_path)
    assert (tmp_path / DIR_NAME / "rules.yaml").read_text(encoding="utf-8") == "rules: []\n"


def test_default_rules_yaml_is_valid(tmp_path):
    from memguard.rules import load_rules, validate_rules
    _init(tmp_path)
    assert validate_rules(tmp_path) == []
    loaded = load_rules(tmp_path)
    assert {r.id for r in loaded} >= {"protect-secrets", "no-dangerous-commands"}
    enabled = {r.id for r in loaded if r.enabled}
    assert "protect-secrets" in enabled
    assert "tests-before-stop" not in enabled  # opt-in, not a surprise
