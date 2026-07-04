"""Rules engine: loading, validation, and per-event evaluation."""

from __future__ import annotations

from memguard import rules
from memguard.rules import Rule


def _payload(tool, tool_input, cwd):
    return {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd)}


# --- loading / validation ---

def test_load_rules_missing_file(root):
    assert rules.load_rules(root) == []


def test_load_rules_parses_yaml(root):
    rules.rules_path(root).write_text(
        "rules:\n  - id: r1\n    type: block_paths\n    paths: ['.env']\n"
        "  - id: r2\n    type: block_commands\n    enabled: false\n    patterns: ['x']\n",
        encoding="utf-8")
    loaded = rules.load_rules(root)
    assert [r.id for r in loaded] == ["r1", "r2"]
    assert loaded[0].enabled and not loaded[1].enabled
    assert loaded[0].data["paths"] == [".env"]


def test_load_rules_broken_yaml_fails_open(root):
    rules.rules_path(root).write_text(":\n  - not yaml [", encoding="utf-8")
    assert rules.load_rules(root) == []


def test_validate_reports_problems(root):
    rules.rules_path(root).write_text(
        "rules:\n"
        "  - id: bad-type\n    type: nonsense\n"
        "  - id: no-params\n    type: block_paths\n"
        "  - id: bad-re\n    type: block_commands\n    patterns: ['(unclosed']\n",
        encoding="utf-8")
    problems = rules.validate_rules(root)
    assert len(problems) == 3


# --- block_paths ---

def test_block_paths_denies_matching_edit(tmp_path):
    r = [Rule("secrets", "block_paths", data={"paths": [".env", "**/*.pem"]})]
    deny = rules.check_pre_tool_use(
        r, _payload("Edit", {"file_path": str(tmp_path / ".env")}, tmp_path))
    assert deny and "secrets" in deny
    deny2 = rules.check_pre_tool_use(
        r, _payload("Write", {"file_path": str(tmp_path / "certs" / "x.pem")}, tmp_path))
    assert deny2


def test_block_paths_allows_other_files(tmp_path):
    r = [Rule("secrets", "block_paths", data={"paths": [".env"]})]
    assert rules.check_pre_tool_use(
        r, _payload("Edit", {"file_path": str(tmp_path / "main.py")}, tmp_path)) is None


def test_disabled_rule_is_ignored(tmp_path):
    r = [Rule("secrets", "block_paths", enabled=False, data={"paths": [".env"]})]
    assert rules.check_pre_tool_use(
        r, _payload("Edit", {"file_path": str(tmp_path / ".env")}, tmp_path)) is None


# --- block_commands ---

def test_block_commands_regex(tmp_path):
    r = [Rule("danger", "block_commands",
              data={"patterns": [r"git push[^|;&]*--force(?!-with-lease)"]})]
    deny = rules.check_pre_tool_use(
        r, _payload("Bash", {"command": "git push origin main --force"}, tmp_path))
    assert deny and "danger" in deny
    ok = rules.check_pre_tool_use(
        r, _payload("Bash", {"command": "git push --force-with-lease"}, tmp_path))
    assert ok is None


def test_block_commands_applies_to_powershell(tmp_path):
    r = [Rule("danger", "block_commands", data={"patterns": ["Remove-Item -Recurse"]})]
    deny = rules.check_pre_tool_use(
        r, _payload("PowerShell", {"command": "Remove-Item -Recurse C:\\"}, tmp_path))
    assert deny


def test_block_commands_bad_regex_skipped(tmp_path):
    r = [Rule("bad", "block_commands", data={"patterns": ["(unclosed"]})]
    assert rules.check_pre_tool_use(
        r, _payload("Bash", {"command": "echo hi"}, tmp_path)) is None


# --- protect_branch ---

def test_protect_branch_blocks_commit_on_main(tmp_path, monkeypatch):
    monkeypatch.setattr(rules, "_git_branch", lambda cwd: "main")
    r = [Rule("no-main", "protect_branch", data={"branches": ["main"]})]
    deny = rules.check_pre_tool_use(
        r, _payload("Bash", {"command": "git commit -m 'x'"}, tmp_path))
    assert deny and "main" in deny


def test_protect_branch_allows_feature_branch(tmp_path, monkeypatch):
    monkeypatch.setattr(rules, "_git_branch", lambda cwd: "feat/x")
    r = [Rule("no-main", "protect_branch", data={"branches": ["main"]})]
    assert rules.check_pre_tool_use(
        r, _payload("Bash", {"command": "git commit -m 'x'"}, tmp_path)) is None


def test_protect_branch_ignores_non_commit_git(tmp_path, monkeypatch):
    monkeypatch.setattr(rules, "_git_branch", lambda cwd: "main")
    r = [Rule("no-main", "protect_branch", data={"branches": ["main"]})]
    assert rules.check_pre_tool_use(
        r, _payload("Bash", {"command": "git log --oneline"}, tmp_path)) is None


# --- run_after_edit ---

def test_run_after_edit_runs_matching_command(tmp_path, monkeypatch):
    ran = {}

    class _P:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kw):
        ran["cmd"] = cmd
        return _P()

    monkeypatch.setattr(rules.shutil, "which", lambda _x: "tool")
    monkeypatch.setattr(rules.subprocess, "run", fake_run)
    r = [Rule("fmt", "run_after_edit", data={"glob": "*.py", "command": "fmt {file}"})]
    notes = rules.run_post_tool_use(
        r, _payload("Edit", {"file_path": str(tmp_path / "x.py")}, tmp_path))
    assert notes == [] and str(tmp_path / "x.py") in ran["cmd"]


def test_run_after_edit_skips_non_matching_glob(tmp_path, monkeypatch):
    monkeypatch.setattr(rules.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))
    r = [Rule("fmt", "run_after_edit", data={"glob": "*.py", "command": "fmt {file}"})]
    assert rules.run_post_tool_use(
        r, _payload("Edit", {"file_path": str(tmp_path / "x.md")}, tmp_path)) == []


def test_run_after_edit_reports_failure(tmp_path, monkeypatch):
    class _P:
        returncode = 1
        stdout = "boom"
        stderr = ""

    monkeypatch.setattr(rules.shutil, "which", lambda _x: "tool")
    monkeypatch.setattr(rules.subprocess, "run", lambda *a, **k: _P())
    r = [Rule("fmt", "run_after_edit", data={"glob": "*.py", "command": "fmt {file}"})]
    notes = rules.run_post_tool_use(
        r, _payload("Write", {"file_path": str(tmp_path / "x.py")}, tmp_path))
    assert notes and "boom" in notes[0]


# --- require_before_stop ---

def test_stop_blocks_on_failing_command(tmp_path, monkeypatch):
    class _P:
        returncode = 1
        stdout = "2 failed"
        stderr = ""

    monkeypatch.setattr(rules.shutil, "which", lambda _x: "python")
    monkeypatch.setattr(rules.subprocess, "run", lambda *a, **k: _P())
    r = [Rule("tests", "require_before_stop", data={"command": "pytest -q"})]
    reason = rules.check_stop(r, {"cwd": str(tmp_path)})
    assert reason and "2 failed" in reason


def test_stop_allows_when_command_passes(tmp_path, monkeypatch):
    class _P:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(rules.shutil, "which", lambda _x: "python")
    monkeypatch.setattr(rules.subprocess, "run", lambda *a, **k: _P())
    r = [Rule("tests", "require_before_stop", data={"command": "pytest -q"})]
    assert rules.check_stop(r, {"cwd": str(tmp_path)}) is None


def test_stop_loop_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(rules.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))
    r = [Rule("tests", "require_before_stop", data={"command": "pytest -q"})]
    assert rules.check_stop(r, {"cwd": str(tmp_path), "stop_hook_active": True}) is None


def test_stop_skips_missing_tool(tmp_path, monkeypatch):
    monkeypatch.setattr(rules.shutil, "which", lambda _x: None)
    r = [Rule("tests", "require_before_stop", data={"command": "notinstalled -q"})]
    assert rules.check_stop(r, {"cwd": str(tmp_path)}) is None
