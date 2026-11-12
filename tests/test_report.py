"""WP5: `memguard report` — stored / recalled / rule firings. Rule firings are
logged by the hooks; the report aggregates them read-only."""

from __future__ import annotations

from click.testing import CliRunner

from memguard import db, report
from memguard import memory as mem
from memguard.cli import cli

_CFG = {"embedding": {"provider": "none"}}


def _invoke(args, input=None):
    return CliRunner(mix_stderr=False).invoke(cli, args, input=input, catch_exceptions=False)


def test_report_empty(conn, root):
    assert "Memory: empty" in report.build_report(conn, root)


def test_report_memory_by_type_and_source(conn, root):
    mem.add_memory(conn, "a fact", "decision", embed=False, source_tool="cli")
    mem.add_memory(conn, "a bug root cause", "bugfix", embed=False, source_tool="cline")
    rep = report.build_report(conn, root)
    assert "2 total" in rep and "decision:1" in rep and "bugfix:1" in rep
    assert "cli:1" in rep and "cline:1" in rep


def test_report_recall_counts(conn, root):
    mem.add_memory(conn, "recalled fact", embed=False)
    mem.add_memory(conn, "ignored fact", embed=False)
    mem.search(conn, "recalled", mode="fts", cfg=_CFG)  # touches access_count
    rep = report.build_report(conn, root)
    assert "1/2 never recalled" in rep
    assert "most recalled" in rep and "recalled fact" in rep


def test_report_superseded_and_anchored(conn, root):
    old, _ = mem.add_memory(conn, "old way", embed=False)
    mem.add_memory(conn, "new way", embed=False, supersedes=old, anchor="*.py")
    rep = report.build_report(conn, root)
    assert "1 superseded" in rep and "1 anchored" in rep


# --- stale but active (orphaned anchor x access_count cross-check) --------- #

def test_stale_active_flags_orphaned_and_recalled_anchor(conn, root):
    mid, _ = mem.add_memory(conn, "old claim about a deleted module", "architecture",
                            embed=False, anchor="deleted_module.py")
    mem.touch(conn, [mid])
    mem.touch(conn, [mid])
    rep = report.build_report(conn, root)
    assert "Stale but active: 1 anchored memorie(s) orphaned" in rep
    assert "1 of those still actively recalled" in rep
    assert f"#{mid} (2x)" in rep and "deleted_module.py" in rep


def test_stale_active_silent_when_anchor_still_resolves(conn, root):
    (root / "still_here.py").write_text("x = 1\n", encoding="utf-8")
    mid, _ = mem.add_memory(conn, "current claim", "architecture", embed=False,
                            anchor="still_here.py")
    mem.touch(conn, [mid])
    assert "Stale but active" not in report.build_report(conn, root)


def test_stale_active_lists_orphan_even_when_never_recalled_but_notes_lower_risk(conn, root):
    mem.add_memory(conn, "nobody asks about this anymore", "decision", embed=False,
                   anchor="also_gone.py")
    rep = report.build_report(conn, root)
    assert "Stale but active: 1 anchored memorie(s) orphaned" in rep
    assert "0 of those still actively recalled" in rep
    assert "none recalled yet" in rep


def test_stale_active_ignores_age_alone(conn, root):
    """Deliberate: a decision/convention stays true indefinitely in this
    model, unlike a personal wiki's time-bound data feeds - only a broken
    anchor is a reliable staleness signal, not sheer age."""
    mid, _ = mem.add_memory(conn, "an old but still-correct decision", "decision",
                            embed=False)
    conn.execute("UPDATE memories SET created_at = datetime('now', '-365 days') WHERE id = ?",
                (mid,))
    conn.commit()
    mem.touch(conn, [mid])
    assert "Stale but active" not in report.build_report(conn, root)


def test_rule_firings_logged_by_hook_and_reported(root):
    from memguard.hooks import handle_hook
    _invoke(["init", str(root)])
    payload = {"tool_name": "Edit", "cwd": str(root),
               "tool_input": {"file_path": str(root / ".env")}}
    code, _o, _e = handle_hook("pre-tool-use", payload)
    assert code == 2  # protect-secrets blocks .env
    rep = report.build_report(db.connect(), db.find_root())
    assert "protect-secrets" in rep and "1 firing(s)" in rep


def test_removed_rule_firings_marked_gone(conn, root):
    report.record_rule_event(conn, "retired-rule", "block")
    report.record_rule_event(conn, "retired-rule", "block")
    rep = report.build_report(conn, root)  # no rules.yaml -> rule is orphaned
    assert "[gone]" in rep and "retired-rule" in rep and "2 firing(s)" in rep


def test_builtin_self_protection_not_marked_gone(conn, root):
    report.record_rule_event(conn, "memguard-self-protection", "block")
    rep = report.build_report(conn, root)
    assert "memguard-self-protection" in rep and "(built-in)" in rep
    assert "[gone]" not in rep and "(removed rule)" not in rep


def test_report_includes_user_section(conn, root):
    from memguard import scopes
    mem.add_memory(conn, "project fact", embed=False)
    uc = scopes.write_conn(None, "user")
    mem.add_memory(uc, "user fact", embed=False)
    rep = report.build_report(conn, root, user_conn=uc)
    uc.close()
    assert "User memory:" in rep and "User recall:" in rep
    assert rep.index("Memory:") < rep.index("User memory:")  # project first


def test_report_no_user_section_without_store(conn, root):
    mem.add_memory(conn, "project only", embed=False)
    assert "User memory" not in report.build_report(conn, root)


def test_cli_report_runs(root):
    _invoke(["init", str(root)])
    _invoke(["add", "a stored decision", "--no-embed"])
    out = _invoke(["report"]).stdout
    assert "Memory:" in out and "Rules:" in out and "Recall:" in out


def test_prune_actions_drops_legacy_probe_rows_even_with_retention_off(conn, root):
    report.record_action(conn, "?", "allow")
    report.record_action(conn, "Bash", "allow", target="git status")
    assert report.prune_actions(conn, 0) == 0
    assert [r["tool"] for r in conn.execute("SELECT tool FROM action_log")] == ["Bash"]
