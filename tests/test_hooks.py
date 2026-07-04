"""Hook dispatcher: exit codes, context injection, recall economy, fail-open."""

from __future__ import annotations

from memguard import memory, rules
from memguard.hooks import handle_hook


def _seed(conn, cfg, *facts):
    for f in facts:
        memory.add_memory(conn, f, "decision", cfg=cfg, embed=False)


def test_pre_tool_use_allows_by_default(root):
    code, out, err = handle_hook("pre-tool-use",
                                 {"tool_name": "Edit", "cwd": str(root),
                                  "tool_input": {"file_path": str(root / "x.py")}})
    assert code == 0 and out == "" and err == ""


def test_pre_tool_use_blocks_with_exit_2(root):
    rules.rules_path(root).write_text(
        "rules:\n  - id: secrets\n    type: block_paths\n    paths: ['.env']\n",
        encoding="utf-8")
    code, _out, err = handle_hook("pre-tool-use",
                                  {"tool_name": "Edit", "cwd": str(root),
                                   "tool_input": {"file_path": str(root / ".env")}})
    assert code == 2 and "secrets" in err


def test_stop_blocks_and_respects_loop_guard(root, monkeypatch):
    rules.rules_path(root).write_text(
        "rules:\n  - id: t\n    type: require_before_stop\n    command: 'x -q'\n",
        encoding="utf-8")

    class _P:
        returncode = 1
        stdout = "failing"
        stderr = ""

    monkeypatch.setattr(rules.shutil, "which", lambda _x: "x")
    monkeypatch.setattr(rules.subprocess, "run", lambda *a, **k: _P())
    code, _o, err = handle_hook("stop", {"cwd": str(root)})
    assert code == 2 and "failing" in err
    code2, _o2, _e2 = handle_hook("stop", {"cwd": str(root), "stop_hook_active": True})
    assert code2 == 0


def test_session_start_micro_index(root, conn, cfg):
    _seed(conn, cfg, "we use postgres", "endpoints return json")
    code, out, _err = handle_hook("session-start", {"cwd": str(root)})
    assert code == 0
    assert "memory_search" in out and "postgres" in out
    from memguard.tokens import count_tokens
    assert count_tokens(out) < 300  # micro-index, not a dump


def test_session_start_silent_on_empty_memory(root, conn):
    code, out, _err = handle_hook("session-start", {"cwd": str(root)})
    assert code == 0 and out == ""


def test_session_start_silent_without_project(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    code, out, _err = handle_hook("session-start", {"cwd": str(tmp_path)})
    assert code == 0 and out == ""


def test_recall_injects_matching_memories(root, conn, cfg):
    _seed(conn, cfg, "auth uses JWT tokens, not sessions")
    code, out, _err = handle_hook(
        "user-prompt-submit", {"cwd": str(root), "prompt": "how does auth work here?"})
    assert code == 0 and "JWT" in out and "<memguard-recall>" in out


def test_recall_silent_on_no_hits(root, conn, cfg):
    _seed(conn, cfg, "auth uses JWT")
    code, out, _err = handle_hook(
        "user-prompt-submit", {"cwd": str(root), "prompt": "unrelated frontend styling"})
    assert code == 0 and out == ""


def test_recall_skips_short_prompts_and_commands(root, conn, cfg):
    _seed(conn, cfg, "auth uses JWT")
    assert handle_hook("user-prompt-submit", {"cwd": str(root), "prompt": "auth"})[1] == ""
    assert handle_hook("user-prompt-submit",
                       {"cwd": str(root), "prompt": "/clear the auth session now"})[1] == ""


def test_recall_respects_token_budget(root, conn, cfg):
    long = "budget test " + "x" * 4000
    _seed(conn, cfg, long)
    code, out, _err = handle_hook(
        "user-prompt-submit", {"cwd": str(root), "prompt": "budget test please"})
    assert code == 0 and out == ""  # single oversized memory cannot fit -> silence


def test_unknown_event_fails_open(root):
    code, _out, err = handle_hook("weird-event", {"cwd": str(root)})
    assert code == 0 and "unknown" in err


def test_internal_error_fails_open(root, monkeypatch):
    import memguard.hooks as hooks_mod
    monkeypatch.setattr(hooks_mod.rules, "load_rules",
                        lambda root: (_ for _ in ()).throw(RuntimeError("boom")))
    code, _out, err = handle_hook("pre-tool-use", {"cwd": str(root), "tool_name": "Edit",
                                                   "tool_input": {"file_path": "x"}})
    assert code == 0 and "fail-open" in err
