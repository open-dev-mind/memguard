"""Bootstrap: idempotent init, non-destructive merges."""

from __future__ import annotations

import json
import sys

from memguard import bootstrap
from memguard.db import DIR_NAME


def _init(tmp_path, **kwargs):
    """Init with `home` isolated under tmp_path so no test touches the real ~."""
    msgs: list[str] = []
    kwargs.setdefault("home", tmp_path / "home")
    bootstrap.init_project(tmp_path, msgs.append, **kwargs)
    return msgs


def test_init_creates_everything(tmp_path):
    _init(tmp_path)
    assert (tmp_path / DIR_NAME / "memory.db").exists()
    assert (tmp_path / DIR_NAME / "config.yaml").exists()
    assert (tmp_path / DIR_NAME / "rules.yaml").exists()
    assert (tmp_path / ".mcp.json").exists()
    assert (tmp_path / ".claude" / "settings.json").exists()
    assert (tmp_path / ".gemini" / "settings.json").exists()
    assert (tmp_path / ".kimi-code" / "mcp.json").exists()
    assert (tmp_path / ".codex" / "config.toml").exists()
    assert (tmp_path / "CLAUDE.md").exists()
    assert (tmp_path / "GEMINI.md").exists()
    assert (tmp_path / ".clinerules").exists()
    assert (tmp_path / "AGENTS.md").exists()


def test_init_is_idempotent(tmp_path):
    _init(tmp_path)
    first = {p: p.read_text(encoding="utf-8")
             for p in [tmp_path / ".mcp.json", tmp_path / ".claude" / "settings.json",
                       tmp_path / ".gemini" / "settings.json",
                       tmp_path / ".kimi-code" / "mcp.json",
                       tmp_path / ".codex" / "config.toml",
                       tmp_path / "CLAUDE.md", tmp_path / "GEMINI.md",
                       tmp_path / "AGENTS.md", tmp_path / ".clinerules",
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


def test_cline_settings_merged_when_cline_installed(tmp_path):
    home = tmp_path / "home"
    (home / ".cline" / "data").mkdir(parents=True)
    _init(tmp_path)
    path = home / ".cline" / "data" / "settings" / "cline_mcp_settings.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    entry = data["mcpServers"]["memguard"]
    assert entry["args"] == ["-m", "memguard", "serve"]
    assert entry["autoApprove"] == ["memory_query"]
    before = path.read_text(encoding="utf-8")
    _init(tmp_path)
    assert path.read_text(encoding="utf-8") == before


def test_cline_legacy_merge_preserves_other_servers(tmp_path):
    home = tmp_path / "home"
    legacy = bootstrap._vscode_user_dir(home) / "globalStorage" / "saoudrizwan.claude-dev"
    (legacy / "settings").mkdir(parents=True)
    (legacy / "settings" / "cline_mcp_settings.json").write_text(
        json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    _init(tmp_path)
    data = json.loads(
        (legacy / "settings" / "cline_mcp_settings.json").read_text(encoding="utf-8"))
    assert set(data["mcpServers"]) == {"other", "memguard"}


def test_cline_skipped_when_not_detected(tmp_path):
    msgs = _init(tmp_path)
    assert not (tmp_path / "home" / ".cline").exists()
    assert any("skip" in m and "Cline" in m for m in msgs)


def test_antigravity_merged_into_every_variant(tmp_path):
    home = tmp_path / "home"
    for sub in ("config", "antigravity-ide"):
        (home / ".gemini" / sub).mkdir(parents=True)
    (home / ".gemini" / "antigravity-ide" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    _init(tmp_path)
    for sub in ("config", "antigravity-ide"):
        path = home / ".gemini" / sub / "mcp_config.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["mcpServers"]["memguard"]["args"] == ["-m", "memguard", "serve"]
    ide = json.loads((home / ".gemini" / "antigravity-ide" / "mcp_config.json")
                     .read_text(encoding="utf-8"))
    assert set(ide["mcpServers"]) == {"other", "memguard"}
    before = (home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8")
    _init(tmp_path)
    assert (home / ".gemini" / "config" / "mcp_config.json").read_text(
        encoding="utf-8") == before


def test_antigravity_skipped_when_not_detected(tmp_path):
    msgs = _init(tmp_path)
    assert any("skip" in m and "Antigravity" in m for m in msgs)


def test_clinerules_block_mentions_project_dir(tmp_path):
    _init(tmp_path)
    text = (tmp_path / ".clinerules").read_text(encoding="utf-8")
    assert bootstrap.MG_START in text
    assert "project_dir" in text


def test_clinerules_directory_gets_memguard_md(tmp_path):
    (tmp_path / ".clinerules").mkdir()
    (tmp_path / ".clinerules" / "own.md").write_text("keep me\n", encoding="utf-8")
    _init(tmp_path)
    assert bootstrap.MG_START in (
        tmp_path / ".clinerules" / "memguard.md").read_text(encoding="utf-8")
    assert (tmp_path / ".clinerules" / "own.md").read_text(encoding="utf-8") == "keep me\n"


def test_style_fable_injected_into_all_three_files(tmp_path):
    msgs: list[str] = []
    bootstrap.init_project(tmp_path, msgs.append, style="fable",
                           home=tmp_path / "home")
    for name in ("CLAUDE.md", "GEMINI.md", "AGENTS.md"):
        text = (tmp_path / name).read_text(encoding="utf-8")
        assert bootstrap.MG_STYLE_START in text, name
        assert "Lead with the outcome" in text, name
    # memory block coexists with the style block (separate markers)
    claude = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert bootstrap.MG_START in claude and bootstrap.MG_STYLE_START in claude


def test_style_is_idempotent_and_updates_only_its_block(tmp_path):
    home = tmp_path / "home"
    bootstrap.init_project(tmp_path, lambda _: None, style="fable", home=home)
    before = {n: (tmp_path / n).read_text(encoding="utf-8")
              for n in ("CLAUDE.md", "GEMINI.md", "AGENTS.md")}
    bootstrap.init_project(tmp_path, lambda _: None, style="fable", home=home)
    for n, text in before.items():
        assert (tmp_path / n).read_text(encoding="utf-8") == text


def test_no_style_means_no_style_block_in_agents_md(tmp_path):
    _init(tmp_path)
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert bootstrap.MG_START in text            # memory block always lands
    assert bootstrap.MG_STYLE_START not in text  # style block only via --style


def test_unknown_style_raises(tmp_path):
    import pytest

    with pytest.raises(ValueError, match="unknown style"):
        bootstrap.init_project(tmp_path, lambda _: None, style="nope",
                               home=tmp_path / "home")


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


def test_style_fable_lands_in_clinerules_too(tmp_path):
    home = tmp_path / "home"
    bootstrap.init_project(tmp_path, lambda _: None, style="fable", home=home)
    text = (tmp_path / ".clinerules").read_text(encoding="utf-8")
    assert bootstrap.MG_START in text          # memguard block still there
    assert bootstrap.MG_STYLE_START in text    # style block appended
    assert "walk the ladder" in text


def test_claude_md_block_carries_compaction_directive(tmp_path):
    bootstrap.init_project(tmp_path, lambda _: None, home=tmp_path / "home")
    text = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert "When compacting" in text and "handoff" in text


def test_init_writes_research_agent_without_model(tmp_path):
    bootstrap.init_project(tmp_path, lambda _: None, home=tmp_path / "home")
    agent = tmp_path / ".claude" / "agents" / "research.md"
    text = agent.read_text(encoding="utf-8")
    assert "name: research" in text and "model:" not in text
    # user edits win on re-init
    agent.write_text("my own agent", encoding="utf-8")
    bootstrap.init_project(tmp_path, lambda _: None, home=tmp_path / "home")
    assert agent.read_text(encoding="utf-8") == "my own agent"


def test_style_block_carries_delegation_line(tmp_path):
    bootstrap.init_project(tmp_path, lambda _: None, style="fable",
                           home=tmp_path / "home")
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "cheapest model that is adequate" in text


def test_all_blocks_carry_consult_mandate(tmp_path):
    (tmp_path / ".clinerules").write_text("mine", encoding="utf-8")
    bootstrap.init_project(tmp_path, lambda _: None, home=tmp_path / "home")
    for name in ("CLAUDE.md", "GEMINI.md", ".clinerules"):
        text = (tmp_path / name).read_text(encoding="utf-8")
        assert "consult" in text, name
        assert "synthesize yourself" in text, name


def test_default_config_yaml_carries_consult_section(tmp_path):
    import yaml
    bootstrap.init_project(tmp_path, lambda _: None, home=tmp_path / "home")
    cfg = yaml.safe_load((tmp_path / DIR_NAME / "config.yaml")
                         .read_text(encoding="utf-8"))
    # default panel is free NIM only; paid entries stay commented examples
    assert cfg["consult"]["panel"] == ["nvidia/nvidia/nemotron-3-ultra-550b-a55b",
                                      "nvidia/minimaxai/minimax-m3.1-flash",
                                      "nvidia/meta/muse-glimmer-30b"]
    assert cfg["consult"]["timeout_s"] == 480


# --- registrations use the current interpreter, not bare `python` ---

def test_hook_commands_use_current_interpreter(tmp_path):
    _init(tmp_path)
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    cmd = data["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert sys.executable in cmd and "memguard hook pre-tool-use" in cmd


def test_mcp_registration_uses_current_interpreter(tmp_path):
    _init(tmp_path)
    data = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert data["mcpServers"]["memguard"]["command"] == sys.executable
    assert data["mcpServers"]["memguard"]["args"] == ["-m", "memguard", "serve"]


def test_settings_merge_recognizes_legacy_bare_python_hooks(tmp_path):
    """Hooks registered by an older memguard (bare `python`) must not be
    duplicated on re-init — the marker matches any interpreter spelling."""
    existing = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
        {"type": "command", "command": "python -m memguard hook pre-tool-use"}]}]}}
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps(existing),
                                                        encoding="utf-8")
    _init(tmp_path)
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    cmds = [h["command"] for e in data["hooks"]["PreToolUse"] for h in e["hooks"]]
    assert cmds == ["python -m memguard hook pre-tool-use"]


def test_pretooluse_matcher_covers_exactly_the_handled_tools():
    matcher = bootstrap.HOOK_DEFS["PreToolUse"]["matcher"]
    assert matcher != "*"
    assert set(matcher.split("|")) == {"Edit", "Write", "MultiEdit", "NotebookEdit",
                                       "Bash", "PowerShell"}


# --- Kimi Code: project MCP + user-level hooks -------------------------------

def test_kimi_mcp_json_merge_preserves_other_servers(tmp_path):
    (tmp_path / ".kimi-code").mkdir()
    (tmp_path / ".kimi-code" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    _init(tmp_path)
    path = tmp_path / ".kimi-code" / "mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data["mcpServers"]) == {"other", "memguard"}
    entry = data["mcpServers"]["memguard"]
    assert entry["command"] == sys.executable
    assert entry["args"] == ["-m", "memguard", "serve"]


def _kimi_hook_tables(text):
    """Parse the appended [[hooks]] entries back; None on 3.10 (no tomllib)."""
    if sys.version_info >= (3, 11):
        import tomllib
        return tomllib.loads(text).get("hooks", [])
    return None


def test_kimi_hooks_appended_when_detected(tmp_path):
    home = tmp_path / "home"
    (home / ".kimi-code").mkdir(parents=True)
    _init(tmp_path)
    text = (home / ".kimi-code" / "config.toml").read_text(encoding="utf-8")
    assert text.count("[[hooks]]") == len(bootstrap.KIMI_HOOK_DEFS) == 5
    assert "SessionStart" not in text  # observation-only in Kimi — not registered
    assert "--client=kimi" in text
    tables = _kimi_hook_tables(text)
    if tables is not None:  # tomllib (3.11+): validate the strict schema for real
        assert [t["event"] for t in tables] == [
            "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "PreCompact"]
        for t in tables:
            assert set(t) <= {"event", "matcher", "command", "timeout"}
            assert bootstrap.HOOK_MARKER in t["command"]
            assert isinstance(t["timeout"], int) and 1 <= t["timeout"] <= 600
        assert tables[0]["command"].endswith("user-prompt-submit --client=kimi")
        assert tables[3]["timeout"] == 300  # Stop: require_before_stop runs suites
        assert "matcher" not in tables[0] and "matcher" in tables[1]


def test_kimi_hooks_preserve_existing_config_and_stay_idempotent(tmp_path):
    home = tmp_path / "home"
    cfg = home / ".kimi-code" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('theme = "dark"\n', encoding="utf-8")
    _init(tmp_path)
    text = cfg.read_text(encoding="utf-8")
    assert 'theme = "dark"' in text and text.count("[[hooks]]") == 5
    _init(tmp_path)
    assert cfg.read_text(encoding="utf-8") == text  # second run changes nothing


def test_kimi_hooks_stale_matcher_updated_in_place(tmp_path):
    home = tmp_path / "home"
    cfg = home / ".kimi-code" / "config.toml"
    cfg.parent.mkdir(parents=True)
    _init(tmp_path)
    old = cfg.read_text(encoding="utf-8").replace(
        bootstrap.HOOK_DEFS["PostToolUse"]["matcher"],
        "Edit|Write|MultiEdit|NotebookEdit",
    ) + '\n[providers.moonshot]\napi_key = "keep-me"\n'
    cfg.write_text(old, encoding="utf-8")
    assert bootstrap.stale_kimi_matchers(old) == ["PostToolUse"]
    _init(tmp_path)
    updated = cfg.read_text(encoding="utf-8")
    assert bootstrap.stale_kimi_matchers(updated) == []
    assert bootstrap.HOOK_DEFS["PostToolUse"]["matcher"] in updated
    assert '[providers.moonshot]\napi_key = "keep-me"' in updated


def test_kimi_hooks_skipped_when_not_detected(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _x: None)
    msgs = _init(tmp_path)
    assert not (tmp_path / "home" / ".kimi-code").exists()
    assert any("skip" in m and "Kimi" in m for m in msgs)


def test_kimi_hooks_detected_via_path_even_without_config_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap.shutil, "which",
                        lambda name: "/usr/bin/kimi" if name == "kimi" else None)
    _init(tmp_path)
    assert (tmp_path / "home" / ".kimi-code" / "config.toml").exists()


def test_kimi_code_home_env_overrides_default_dir(tmp_path, monkeypatch):
    kimi_home = tmp_path / "custom-kimi"
    kimi_home.mkdir()
    monkeypatch.setenv("KIMI_CODE_HOME", str(kimi_home))
    _init(tmp_path)
    assert (kimi_home / "config.toml").exists()
    assert not (tmp_path / "home" / ".kimi-code").exists()


def test_agents_md_block_written_and_updates_between_markers(tmp_path):
    _init(tmp_path)
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert bootstrap.MG_START in text
    assert "project_dir" in text  # fallback hint for global registrations
    assert "rules.yaml" in text   # hard-rules note
    assert "consult" in text


def test_agents_md_block_preserves_surrounding_content(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# My agents\n\nkeep me\n", encoding="utf-8")
    _init(tmp_path)
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "keep me" in text and bootstrap.MG_START in text


def test_codex_config_merge_preserves_existing_settings(tmp_path):
    (tmp_path / ".codex").mkdir()
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.write_text('model = "gpt-5-codex"\n\n[mcp_servers.other]\ncommand = "npx"\n',
                   encoding="utf-8")
    _init(tmp_path)
    text = cfg.read_text(encoding="utf-8")
    assert 'model = "gpt-5-codex"' in text
    assert "[mcp_servers.other]" in text
    assert "[mcp_servers.memguard]" in text
    try:
        import tomllib
    except ImportError:
        tomllib = None
    if tomllib is not None:
        parsed = tomllib.loads(text)
        assert parsed["model"] == "gpt-5-codex"
        assert parsed["mcp_servers"]["memguard"]["args"] == ["-m", "memguard", "serve"]
    _init(tmp_path)
    assert cfg.read_text(encoding="utf-8") == text
