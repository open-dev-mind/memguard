"""CLI surface: end-to-end through click's runner (still offline)."""

from __future__ import annotations

import json
import shutil
import sys

import pytest
from click.testing import CliRunner

from memguard.cli import cli


def _invoke(args, input=None):
    return CliRunner().invoke(cli, args, input=input, catch_exceptions=False)


def test_init_add_search_stats_flow(root):
    assert _invoke(["init", str(root)]).exit_code == 0
    r = _invoke(["add", "we ship on fridays", "--type=convention", "--no-embed"])
    assert r.exit_code == 0 and "saved #" in r.output
    r = _invoke(["search", "fridays", "--mode=fts"])
    assert "we ship on fridays" in r.output
    r = _invoke(["stats"])
    assert "total: 1" in r.output


def test_add_from_file(root, tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text("step one: build the parser", encoding="utf-8")
    r = _invoke(["add", "--from-file", str(plan), "--no-embed"])
    assert r.exit_code == 0
    assert "parser" in _invoke(["search", "parser", "--mode=fts"]).output


def test_add_requires_content(root):
    r = CliRunner().invoke(cli, ["add"])
    assert r.exit_code != 0


def test_context_command(root):
    _invoke(["add", "database is sqlite", "--no-embed"])
    r = _invoke(["context", "--budget", "200"])
    assert "sqlite" in r.output


def test_reembed_requires_provider(root, monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "")  # keep a stray parent .env from re-adding it
    _invoke(["add", "keyless memory", "--no-embed"])
    r = CliRunner().invoke(cli, ["reembed"])
    assert r.exit_code != 0 and "provider" in r.output


def test_gc_preview_default(root):
    _invoke(["add", "fresh memory", "--no-embed"])
    r = _invoke(["gc", "--older-than", "90d"])
    assert "nothing to prune" in r.output


def test_gc_zero_roi_flags_dead_memory_regardless_of_age(root):
    from memguard import db as db_mod

    _invoke(["add", "fresh but never-consumed memory", "--no-embed"])
    conn = db_mod.connect(root / ".memguard" / "memory.db")
    for i in range(3):
        conn.execute(
            "INSERT INTO recall_roi (session_id, scope, memory_id, injected, used, tokens) "
            "VALUES (?, 'project', 1, 1, 0, 20)", (f"s{i}",))
    conn.commit()
    conn.close()
    # fresh -> age criterion alone would not flag it
    r = _invoke(["gc", "--older-than", "90d"])
    assert "nothing to prune" in r.output
    r = _invoke(["gc", "--older-than", "90d", "--zero-roi", "--min-injections", "3"])
    assert "#1" in r.output and "[zero-roi]" in r.output
    r = _invoke(["gc", "--older-than", "90d", "--zero-roi", "--min-injections", "3", "--commit"])
    assert "deleted 1" in r.output


def test_gc_zero_roi_off_by_default(root):
    from memguard import db as db_mod

    _invoke(["add", "fresh but never-consumed memory", "--no-embed"])
    conn = db_mod.connect(root / ".memguard" / "memory.db")
    conn.execute("INSERT INTO recall_roi (session_id, scope, memory_id, injected, used, tokens) "
                "VALUES ('s0', 'project', 1, 1, 0, 20)")
    conn.commit()
    conn.close()
    r = _invoke(["gc", "--older-than", "90d"])
    assert "nothing to prune" in r.output


def test_hook_command_exit_codes(root):
    _invoke(["init", str(root)])
    payload = json.dumps({"tool_name": "Edit", "cwd": str(root),
                          "tool_input": {"file_path": str(root / ".env")}})
    r = CliRunner(mix_stderr=False).invoke(cli, ["hook", "pre-tool-use"], input=payload)
    assert r.exit_code == 2  # default protect-secrets rule blocks .env edits

    ok = json.dumps({"tool_name": "Edit", "cwd": str(root),
                     "tool_input": {"file_path": str(root / "main.py")}})
    r2 = CliRunner().invoke(cli, ["hook", "pre-tool-use"], input=ok)
    assert r2.exit_code == 0


def test_hook_command_survives_garbage_stdin(root):
    r = CliRunner().invoke(cli, ["hook", "session-start"], input="not json at all")
    assert r.exit_code == 0


def test_hook_command_accepts_client_option(root):
    _invoke(["init", str(root)])
    payload = json.dumps({"cwd": str(root), "prompt": "hello there",
                          "session_id": "cli-k1"})
    r = CliRunner().invoke(cli, ["hook", "user-prompt-submit", "--client=kimi"],
                           input=payload)
    assert r.exit_code == 0


def test_hook_command_blocks_kimi_style_edit(root):
    """Kimi's Edit passes tool_input.path (not file_path) — rules still bite."""
    _invoke(["init", str(root)])
    payload = json.dumps({"tool_name": "Edit", "cwd": str(root),
                          "tool_input": {"path": str(root / ".env")}})
    r = CliRunner(mix_stderr=False).invoke(cli, ["hook", "pre-tool-use"], input=payload)
    assert r.exit_code == 2


def test_rules_show_and_check(root):
    _invoke(["init", str(root)])
    r = _invoke(["rules", "show"])
    assert "protect-secrets" in r.output
    assert _invoke(["rules", "check"]).exit_code == 0


@pytest.mark.skipif(shutil.which("git") is None, reason="needs a real git binary")
def test_rules_redteam_reports_and_gates():
    r = _invoke(["rules", "redteam"])
    assert r.exit_code == 0
    assert "bypass-rate:" in r.output

    gated = _invoke(["rules", "redteam", "--max-bypass-rate=-0.1"])
    assert gated.exit_code != 0
    assert "bypass-rate" in gated.output and "above threshold" in gated.output


def test_show_command(root):
    _invoke(["add", "database is sqlite with WAL", "--no-embed", "--tags", "db,storage"])
    r = _invoke(["show", "1"])
    assert r.exit_code == 0
    assert "#1" in r.output and "database is sqlite with WAL" in r.output
    assert "tags:" in r.output
    missing = CliRunner().invoke(cli, ["show", "9"])
    assert missing.exit_code != 0


# --- strict project-root resolution: never plant a .memguard/ in a random cwd ---

@pytest.mark.parametrize("args", [
    ["stats"],
    ["show", "1"],
    ["handoff"],
    ["questions"],
    ["questions", "add", "is the deploy automated?"],
    ["questions", "close", "1"],
    ["gc"],
    ["supersede", "2", "1"],
    ["reembed"],
    ["add", "a memory", "--no-embed"],
    ["search", "auth", "--mode=fts"],
    ["search", "auth", "--mode=fts", "--scope=project"],
    ["report"],
    ["roi"],
    ["similar"],
])
def test_project_commands_refuse_without_project(tmp_path, monkeypatch, args):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    r = CliRunner(mix_stderr=False).invoke(cli, args)
    assert r.exit_code != 0, args
    assert "memguard init" in r.stderr, args
    assert not (tmp_path / ".memguard").exists(), args


def test_user_scope_commands_work_without_project(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    r = _invoke(["add", "a personal preference", "--scope=user", "--no-embed"])
    assert r.exit_code == 0 and "saved #" in r.output
    r = _invoke(["search", "preference", "--mode=fts", "--scope=user"])
    assert r.exit_code == 0 and "personal preference" in r.output
    assert not (tmp_path / ".memguard").exists()


def test_hook_stdout_is_utf8_despite_legacy_locale(tmp_path):
    """Hook stdout is read by the AI CLI as UTF-8; without forcing the
    encoding, Windows emits it in the console codepage and the injected
    context shows mojibake. PYTHONIOENCODING simulates that locale."""
    import os
    import subprocess
    import sys

    (tmp_path / ".memguard").mkdir()
    env = {**os.environ, "PYTHONIOENCODING": "cp1250",
           "MEMGUARD_HOME": str(tmp_path / "mg-home")}
    goal = "przełączyć kolejkę na żółty tryb (ąćęłńóśźż)"
    r = subprocess.run([sys.executable, "-m", "memguard", "handoff",
                        "--goal", goal],
                       capture_output=True, cwd=tmp_path, env=env, timeout=60)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    payload = json.dumps({"cwd": str(tmp_path)}, ensure_ascii=False)
    r = subprocess.run([sys.executable, "-m", "memguard", "hook", "session-start"],
                       input=payload.encode("utf-8"), capture_output=True,
                       cwd=tmp_path, env=env, timeout=60)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    assert goal in r.stdout.decode("utf-8")


def test_consult_command_prints_statuses(root, monkeypatch):
    from memguard import llm

    def fake_consult(question, *, cfg, out_dir, panel=None, context=None):
        assert question == "which db?" and panel == ["nvidia/a", "moonshot/kimi-k3"]
        return [{"entry": "nvidia/a", "status": "ok",
                 "path": str(out_dir / "nvidia_a.md"), "seconds": 2},
                {"entry": "moonshot/kimi-k3", "status": "error",
                 "detail": "HTTP 429", "seconds": 1}]

    monkeypatch.setattr(llm, "consult", fake_consult)
    r = _invoke(["consult", "which db?", "--models", "nvidia/a, moonshot/kimi-k3"])
    assert r.exit_code == 0, r.output
    assert "1/2 answered" in r.output and "HTTP 429" in r.output


def test_consult_command_refuses_without_project(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    r = CliRunner(mix_stderr=False).invoke(cli, ["consult", "q"])
    assert r.exit_code != 0 and "memguard init" in r.stderr
    assert not (tmp_path / ".memguard").exists()


def test_freeze_and_unfreeze_toggle_write_protection(root):
    import os
    _invoke(["init", str(root)])
    rules_path = root / ".memguard" / "rules.yaml"
    r = _invoke(["freeze"])
    assert r.exit_code == 0 and not os.access(rules_path, os.W_OK)
    r = _invoke(["unfreeze"])
    assert r.exit_code == 0 and os.access(rules_path, os.W_OK)


def test_review_accept_moves_candidate_into_memory(root):
    from memguard import db as db_mod
    conn = db_mod.connect(root / ".memguard" / "memory.db")
    conn.execute("INSERT INTO capture_queue (content) VALUES "
                 "('we decided to use click for the CLI because of its API')")
    conn.commit()
    conn.close()
    r = _invoke(["review"])
    assert r.exit_code == 0 and "click for the CLI" in r.output
    r = _invoke(["review", "--accept", "1", "--type", "decision"])
    assert r.exit_code == 0 and "-> memory #" in r.output
    r = _invoke(["search", "click CLI", "--mode=fts", "--scope=project"])
    assert "click for the CLI" in r.output


def test_review_scan_disabled_by_default(root):
    """Consult #58 backlog item 3 audit (2026-07-24): on this project's own
    queue, 0/12 candidates were ever accepted - an agent that already saves
    via memory_add makes passive capture pure review overhead, not a safety
    net. Off unless a human opts in via config.yaml."""
    r = _invoke(["review", "--scan"])
    assert r.exit_code != 0
    assert "capture is disabled by default" in r.output


def test_review_scan_works_when_enabled(root):
    (root / ".memguard" / "config.yaml").write_text(
        "capture:\n  enabled: true\n", encoding="utf-8")
    r = _invoke(["review", "--scan"])
    assert r.exit_code == 0 and "scanned:" in r.output


def test_review_reject_all(root):
    from memguard import db as db_mod
    conn = db_mod.connect(root / ".memguard" / "memory.db")
    conn.execute("INSERT INTO capture_queue (content) VALUES ('candidate one xyz')")
    conn.execute("INSERT INTO capture_queue (content) VALUES ('candidate two xyz')")
    conn.commit()
    conn.close()
    r = _invoke(["review", "--reject-all"])
    assert r.exit_code == 0 and "rejected 2" in r.output and "no open candidates" in r.output


def test_review_stdout_is_utf8_despite_legacy_locale(tmp_path):
    """`review` prints real candidate content, often non-ASCII; without
    forcing the encoding, Windows emits it in the console codepage under a
    legacy locale and Polish diacritics come out as mojibake (memory #30)."""
    import os
    import subprocess
    import sys

    from memguard import db as db_mod

    (tmp_path / ".memguard").mkdir()
    conn = db_mod.connect(tmp_path / ".memguard" / "memory.db")
    conn.execute("INSERT INTO capture_queue (content) VALUES "
                 "('decyzja: przełączyć kolejkę na żółty tryb (ąćęłńóśźż)')")
    conn.commit()
    conn.close()
    env = {**os.environ, "PYTHONIOENCODING": "cp1250",
          "MEMGUARD_HOME": str(tmp_path / "mg-home")}
    r = subprocess.run([sys.executable, "-m", "memguard", "review"],
                       capture_output=True, cwd=tmp_path, env=env, timeout=60)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    assert "żółty tryb (ąćęłńóśźż)".encode("utf-8") in r.stdout


def test_models_survives_non_cp1250_catalog_note(tmp_path):
    """Vendor catalog notes carry characters cp1250 cannot encode (U+2011 in
    NVIDIA's own descriptions); under a legacy locale that aborted the whole
    listing mid-way with UnicodeEncodeError instead of printing it."""
    import os
    import subprocess
    import sys
    import time

    (tmp_path / ".memguard").mkdir()
    home = tmp_path / "mg-home"
    (home / ".memguard").mkdir(parents=True)
    (home / ".memguard" / "models_cache.json").write_text(json.dumps({
        "fetched_at": time.time(),
        "models": [{"id": "vendor/model:free", "context": 128000,
                    "note": "NVIDIA‑Nemotron‑Nano reasoning model"}],
    }), encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "cp1250", "MEMGUARD_HOME": str(home)}
    env.pop("NVIDIA_API_KEY", None)  # keep the run offline: NIM half returns []
    r = subprocess.run([sys.executable, "-m", "memguard", "models"],
                       capture_output=True, cwd=tmp_path, env=env, timeout=60)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    assert b"vendor/model:free" in r.stdout


def test_similar_reports_no_pairs_on_empty_memory(root):
    r = _invoke(["similar"])
    assert r.exit_code == 0 and "No candidate pairs" in r.output


def test_similar_surfaces_candidate_pair(root):
    from memguard import db as db_mod
    from memguard import memory as mem_mod
    conn = db_mod.connect(root / ".memguard" / "memory.db")
    a, _ = mem_mod.add_memory(conn, "auth uses JWT tokens", "decision",
                              cfg={"embedding": {"provider": "none"}}, embed=False)
    b, _ = mem_mod.add_memory(conn, "auth via JWT sessions", "decision",
                              cfg={"embedding": {"provider": "none"}}, embed=False)
    conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                 (db_mod.vec_to_blob([1.0, 0.0]), a))
    conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                 (db_mod.vec_to_blob([0.8, 0.6]), b))
    conn.commit()
    conn.close()
    r = _invoke(["similar", "--min-score", "0.7", "--max-score", "0.9"])
    assert r.exit_code == 0
    assert f"#{a}" in r.output and f"#{b}" in r.output
    assert "memguard supersede" in r.output


def test_show_and_search_survive_a_legacy_locale(tmp_path):
    """Memory content is text this project did not author. `review` and
    `models` each got the UTF-8 fix only after breaking in production;
    `show`/`search` print the same kind of text and never had it, so the fix
    now lives in the group callback and covers every command at once."""
    import os
    import subprocess
    import sys

    from memguard import db as db_mod
    from memguard import memory as mem_mod

    (tmp_path / ".memguard").mkdir()
    conn = db_mod.connect(tmp_path / ".memguard" / "memory.db")
    # U+2011 is exactly what aborted `models`; cp1250 cannot encode it
    mem_mod.add_memory(conn, "przełącz na żółty tryb NVIDIA\u2011Nemotron (ąćęłńóśźż)",
                       "decision", cfg={"embedding": {"provider": "none"}}, embed=False)
    conn.close()
    env = {**os.environ, "PYTHONIOENCODING": "cp1250",
           "MEMGUARD_HOME": str(tmp_path / "mg-home")}
    for args in (["show", "1"], ["search", "żółty", "--mode=fts"]):
        r = subprocess.run([sys.executable, "-m", "memguard", *args],
                           capture_output=True, cwd=tmp_path, env=env, timeout=60)
        assert r.returncode == 0, (args, r.stderr.decode("utf-8", "replace"))
        assert "żółty tryb NVIDIA\u2011Nemotron".encode() in r.stdout, args


def test_annotate_command_fixes_metadata_and_refuses_bad_type(root, conn):
    from memguard import memory as mem_mod

    mem_mod.add_memory(conn, "presence in the catalog does not mean callable",
                       "bugfix", cfg={"embedding": {"provider": "none"}}, embed=False)
    runner = CliRunner()
    bad = runner.invoke(cli, ["annotate", "1", "--type", "failure"])
    assert bad.exit_code != 0 and "intent" in bad.output

    ok = runner.invoke(cli, ["annotate", "1", "--type", "failure",
                             "--intent", "how to pick a model from the catalog",
                             "--anchor", "memguard/llm.py"])
    assert ok.exit_code == 0, ok.output
    row = mem_mod.get_memory(conn, 1)
    assert row["type"] == "failure" and row["anchor"] == "memguard/llm.py"


def test_annotate_warns_about_an_anchor_matching_nothing(root, conn):
    from memguard import memory as mem_mod

    mem_mod.add_memory(conn, "a fact", "decision",
                       cfg={"embedding": {"provider": "none"}}, embed=False)
    res = CliRunner().invoke(cli, ["annotate", "1", "--anchor", "nope/gone.py"])
    assert res.exit_code == 0 and "matches nothing" in res.output


def test_annotate_needs_something_to_change(root, conn):
    res = CliRunner().invoke(cli, ["annotate", "1"])
    assert res.exit_code != 0 and "nothing to change" in res.output


def test_reembed_user_scope_works_without_project(tmp_path, monkeypatch):
    from memguard import embed
    from memguard import memory as mem_mod

    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    _invoke(["add", "a personal preference", "--scope=user", "--no-embed"])
    monkeypatch.setattr(embed, "resolve_provider", lambda _cfg: "nvidia")
    monkeypatch.setattr(mem_mod, "reembed", lambda _conn, **_kw: (1, 1))
    res = _invoke(["reembed", "--scope=user"])
    assert res.exit_code == 0 and "embedded 1/1" in res.output
    assert not (tmp_path / ".memguard").exists()


def test_fast_args_accepts_plain_hook_calls_and_defers_the_rest():
    from memguard.hooks import fast_args

    assert fast_args(["pre-tool-use"]) == ("pre-tool-use", None)
    assert fast_args(["stop", "--client", "kimi"]) == ("stop", "kimi")
    assert fast_args(["--client=kimi", "user-prompt-submit"]) == ("user-prompt-submit", "kimi")
    # anything click would answer with help or an error stays with click
    for argv in ([], ["--help"], ["no-such-event"], ["stop", "extra"], ["stop", "--client"],
                 ["stop", "--verbose"]):
        assert fast_args(argv) is None


def test_hook_fast_path_blocks_without_importing_click(root):
    import subprocess

    (root / ".memguard" / "rules.yaml").write_text(
        "rules:\n  - id: secrets\n    type: block_paths\n    paths: ['.env']\n", encoding="utf-8")
    payload = json.dumps({"tool_name": "Edit", "cwd": str(root),
                          "tool_input": {"file_path": str(root / ".env")}})
    probe = ("import sys, runpy\n"
             "sys.argv = ['memguard', 'hook', 'pre-tool-use']\n"
             "try:\n"
             "    runpy.run_module('memguard', run_name='__main__')\n"
             "except SystemExit as exc:\n"
             "    sys.stderr.write('click-loaded' if 'click' in sys.modules else 'click-free')\n"
             "    raise\n")
    r = subprocess.run([sys.executable, "-c", probe], input=payload.encode("utf-8"),
                       capture_output=True)
    err = r.stderr.decode("utf-8")
    assert r.returncode == 2 and "MemGuard blocked this" in err
    assert "click-free" in err

    # a call the fast path does not recognise still reaches click's own error
    r = subprocess.run([sys.executable, "-m", "memguard", "hook", "no-such-event"],
                       capture_output=True)
    assert r.returncode == 2 and b"Invalid value" in r.stderr
