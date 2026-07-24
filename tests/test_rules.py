"""Rules engine: loading, validation, and per-event evaluation."""

from __future__ import annotations

import pytest

from memguard import bootstrap, rules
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


def test_block_paths_matches_root_level_file_against_double_star_pattern(tmp_path):
    """"**/*.pem" is meant to cover any depth including the project root —
    plain fnmatch needs a literal '/' in the target to match a "**/" pattern,
    so a root-level secret.pem used to fall through unprotected."""
    r = [Rule("secrets", "block_paths", data={"paths": ["**/*.pem", "**/id_rsa*"]})]
    assert rules.check_pre_tool_use(
        r, _payload("Edit", {"file_path": str(tmp_path / "secret.pem")}, tmp_path))
    assert rules.check_pre_tool_use(
        r, _payload("Edit", {"file_path": str(tmp_path / "id_rsa")}, tmp_path))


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


# --- protect_tests ---

def test_protect_tests_blocks_write_over_existing(tmp_path):
    tf = tmp_path / "tests" / "test_x.py"
    tf.parent.mkdir()
    tf.write_text("def test_a(): assert True", encoding="utf-8")
    r = [Rule("spec", "protect_tests", data={"paths": ["tests/**"]})]
    deny = rules.check_pre_tool_use(r, _payload("Write", {"file_path": str(tf)}, tmp_path))
    assert deny and "spec" in deny


def test_protect_tests_allows_new_test_file(tmp_path):
    r = [Rule("spec", "protect_tests", data={"paths": ["tests/**"]})]
    assert rules.check_pre_tool_use(
        r, _payload("Write", {"file_path": str(tmp_path / "tests" / "test_new.py")},
                    tmp_path)) is None


def test_protect_tests_blocks_edit_of_existing_test(tmp_path):
    tf = tmp_path / "tests" / "test_x.py"
    r = [Rule("spec", "protect_tests", data={"paths": ["tests/**"]})]
    deny = rules.check_pre_tool_use(r, _payload(
        "Edit", {"file_path": str(tf), "old_string": "def test_a():\n    assert 1 == 1"},
        tmp_path))
    assert deny and "spec" in deny


def test_protect_tests_allows_non_test_edit(tmp_path):
    tf = tmp_path / "tests" / "test_x.py"
    r = [Rule("spec", "protect_tests", data={"paths": ["tests/**"]})]
    # editing a non-test region (no test signature in the removed text) is fine
    assert rules.check_pre_tool_use(r, _payload(
        "Edit", {"file_path": str(tf), "old_string": "import os"}, tmp_path)) is None


def test_protect_tests_ignores_non_test_paths(tmp_path):
    r = [Rule("spec", "protect_tests", data={"paths": ["tests/**"]})]
    assert rules.check_pre_tool_use(r, _payload(
        "Write", {"file_path": str(tmp_path / "src" / "main.py")}, tmp_path)) is None


# --- confine_to_project ---

def test_confine_blocks_edit_outside_root(tmp_path):
    r = [Rule("stay", "confine_to_project")]
    outside = tmp_path.parent / "other-project" / "x.py"
    deny = rules.check_pre_tool_use(
        r, _payload("Edit", {"file_path": str(outside)}, tmp_path), root=tmp_path)
    assert deny and "stay" in deny


def test_confine_allows_edit_inside_root(tmp_path):
    r = [Rule("stay", "confine_to_project")]
    inside = tmp_path / "src" / "x.py"
    assert rules.check_pre_tool_use(
        r, _payload("Edit", {"file_path": str(inside)}, tmp_path), root=tmp_path) is None


# --- validation of the new types ---

def test_validate_new_rule_types(root):
    rules.rules_path(root).write_text(
        "rules:\n"
        "  - id: t\n    type: protect_tests\n"          # missing 'paths'
        "  - id: c\n    type: confine_to_project\n",     # needs no params -> ok
        encoding="utf-8")
    problems = rules.validate_rules(root)
    assert len(problems) == 1 and "t: missing 'paths'" in problems[0]


# --- built-in self-protection (rules.yaml / config.yaml are human-controlled) ---

def test_self_protection_blocks_rules_and_config_edits(root):
    for name in ("rules.yaml", "config.yaml"):
        fp = str(root / ".memguard" / name)
        deny = rules.check_pre_tool_use(
            [], _payload("Edit", {"file_path": fp}, root), root=root)
        assert deny and "memguard-self-protection" in deny, name
        assert "allow_self_edit" in deny


def test_self_protection_opt_out_allows_edits(root):
    fp = str(root / ".memguard" / "rules.yaml")
    assert rules.check_pre_tool_use(
        [], _payload("Edit", {"file_path": fp}, root), root=root,
        allow_self_edit=True) is None


def test_self_protection_leaves_other_memguard_files_alone(root):
    fp = str(root / ".memguard" / "notes.txt")
    assert rules.check_pre_tool_use(
        [], _payload("Edit", {"file_path": fp}, root), root=root) is None


def test_self_protection_does_not_hook_shell_commands(root):
    # documented limitation: a tripwire on the edit path, not a sandbox
    cmd = "echo x > " + str(root / ".memguard" / "rules.yaml")
    assert rules.check_pre_tool_use(
        [], _payload("Bash", {"command": cmd}, root), root=root) is None


# --- run_after_edit {file} quoting (command injection) ---

def test_run_after_edit_quotes_hostile_filename(tmp_path, monkeypatch):
    import os
    import sys
    # a real interpreter must back `python` regardless of the ambient PATH
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable)
                       + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(rules.shutil, "which", lambda _x: "python")
    evil = tmp_path / "evil & mkdir PWNED & .py"
    evil.write_text("x", encoding="utf-8")
    r = [Rule("fmt", "run_after_edit",
              data={"glob": "*.py",
                    "command": "python -c \"import sys; print('LEGIT'); sys.exit(1)\" {file}"})]
    notes = rules.run_post_tool_use(r, _payload("Edit", {"file_path": str(evil)}, tmp_path))
    assert notes and "LEGIT" in notes[0]      # the legit command ran and is reported
    assert not (tmp_path / "PWNED").exists()  # the injected suffix did not


# --- default no-dangerous-commands patterns ---

def _default_command_rule(root):
    rules.rules_path(root).write_text(bootstrap.DEFAULT_RULES_YAML, encoding="utf-8")
    return next(r for r in rules.load_rules(root)
                if r.id == "no-dangerous-commands" and r.enabled)


@pytest.mark.parametrize("cmd", [
    "git push -f origin main",
    "git push origin main -f",
    "git push --force origin main",
    "git push -fu origin main",
    "git push -uf origin main",
    "rm -rf /",
    "rm -fr ~",
    "rm -r -f /",
    "rm -f -r ~",
    "Remove-Item -Recurse -Force C:\\",
    "Remove-Item C:\\ -Recurse -Force",
    'Remove-Item -Recurse -Force "C:\\"',
    "Remove-Item -Force -Recurse ~",
    "Remove-Item -Recurse -Force ~/",
    "remove-item -recurse -force $env:USERPROFILE",
    'Remove-Item -Recurse -Force "%USERPROFILE%"',
    "Remove-Item -Recurse -Force $HOME",
])
def test_default_patterns_block_bypasses(root, cmd):
    deny = rules.check_pre_tool_use(
        [_default_command_rule(root)], _payload("Bash", {"command": cmd}, root))
    assert deny, cmd


@pytest.mark.parametrize("cmd", [
    "git push --force-with-lease origin main",
    "git push --follow-tags",
    "git push origin main",
    "git push origin fix-f",
    "rm -rf ./build",
    "rm -rf node_modules",
    "Remove-Item -Recurse ./build",
    "Remove-Item -Recurse -Force ./build",
    "Remove-Item -Force -Recurse C:\\projects\\foo\\build",
    "Remove-Item -Recurse -Force C:\\x",
])
def test_default_patterns_keep_legit_commands_allowed(root, cmd):
    assert rules.check_pre_tool_use(
        [_default_command_rule(root)], _payload("Bash", {"command": cmd}, root)) is None
