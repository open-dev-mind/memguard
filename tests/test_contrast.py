"""`memguard contrast`: sample extraction, verdicts, storage, resume, report.

Model calls go through an injected fake caller; nothing touches the network.
"""

from __future__ import annotations

import json

from click.testing import CliRunner

from memguard import contrast, roi
from memguard import memory as mem
from memguard.cli import cli
from memguard.report import build_report

_CFG = {"embedding": {"provider": "none"},
        "contrast": {"generator": "nvidia/gen", "judge": "nvidia/judge", "concurrency": 1}}


def _user(text):
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}})


def _tool_result():
    return json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "ok"}]}})


def _assistant(text):
    return json.dumps({"type": "assistant",
                       "message": {"content": [{"type": "text", "text": text}]}})


def _recall(*ids, event="UserPromptSubmit"):
    items = "\n".join(
        f"- {'[user] ' if s == 'user' else ''}#{i} [decision] snippet -> memory_query({i})"
        for s, i in ids)
    return json.dumps({"type": "attachment", "attachment": {
        "type": "hook_success", "hookEvent": event,
        "content": f"<memguard-recall>Possibly relevant memory:\n{items}\n</memguard-recall>"}})


def test_extract_pairs_prompt_with_recalled_ids_and_previous_reply():
    lines = [_assistant("I propose plan X."),
             _user("<system-reminder>noise</system-reminder>ok, do it"),
             _recall(("project", 3), ("user", 4)),
             _tool_result(),
             _recall(("project", 3))]  # same prompt, same memory: one sample
    out = contrast.extract_samples(lines, "s1")
    assert [(s["scope"], s["memory_id"]) for s in out] == [("project", 3), ("user", 4)]
    assert out[0]["prompt"] == "ok, do it"
    assert out[0]["prev"] == "I propose plan X."


def test_extract_ignores_non_prompt_hooks_and_tool_results():
    lines = [_user("first"), _recall(("project", 1), event="SessionStart"), _tool_result()]
    assert contrast.extract_samples(lines, "s1") == []


def test_verdicts():
    assert contrast.verdict(0, 2) == "changed"
    assert contrast.verdict(0, 1) == "changed"
    assert contrast.verdict(2, 2) == "redundant"
    assert contrast.verdict(1, 0) == "no_effect"
    assert contrast.verdict(None, 2) is None


def test_parse_applies_tolerates_prose_and_rejects_out_of_range():
    assert contrast.parse_applies('sure: {"applies": 2}') == 2
    assert contrast.parse_applies('{"applies": 5}') is None
    assert contrast.parse_applies("no json") is None


def _write_transcript(root, sid, lines):
    tdir = roi.transcript_dir(root)
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / f"{sid}.jsonl").write_text("\n".join(lines), encoding="utf-8")


def _fake_caller(calls):
    """Generator echoes whether the memory was in its input; judge scores that."""
    def call(entry, system, content):
        calls.append(entry)
        if entry == "nvidia/gen":
            recalled = "<memguard-recall>" in content and "JWT" in content
            return "uses JWT" if recalled else "generic plan"
        applies = "uses JWT" in content.split("AGENT ANSWER:")[1]
        return '{"applies": 2}' if applies else '{"applies": 0}'
    return call


def test_run_stores_verdicts_and_resumes(root, conn):
    mid, _ = mem.add_memory(conn, "Auth uses JWT tokens.", "decision", cfg=_CFG, embed=False)
    other, _ = mem.add_memory(conn, "Deploy on tag push.", "convention", cfg=_CFG, embed=False)
    _write_transcript(root, "s1", [_user("how do we do auth?"),
                                   _recall(("project", mid), ("project", other))])
    calls = []
    out = contrast.run(conn, root, cfg=_CFG, call=_fake_caller(calls))
    assert {r["memory_id"]: r["verdict"] for r in out} == {mid: "changed", other: "no_effect"}
    assert len(calls) == 8  # 4 per sample
    stored = conn.execute("SELECT COUNT(*) FROM contrast_results").fetchone()[0]
    assert stored == 2
    assert contrast.run(conn, root, cfg=_CFG, call=_fake_caller(calls)) == []  # already judged
    assert "changed 1 (50%)" in contrast.format_summary(conn)
    assert "Contrast: 2 judged" in build_report(conn, root)


def test_run_failure_is_reported_not_stored(root, conn):
    mid, _ = mem.add_memory(conn, "Auth uses JWT tokens.", "decision", cfg=_CFG, embed=False)
    _write_transcript(root, "s1", [_user("auth?"), _recall(("project", mid))])

    def boom(entry, system, content):
        raise contrast.llm.LLMError("HTTP 410")
    out = contrast.run(conn, root, cfg=_CFG, call=boom)
    assert out[0]["error"].startswith("HTTP 410")
    assert conn.execute("SELECT COUNT(*) FROM contrast_results").fetchone()[0] == 0


def test_deleted_memory_is_skipped(root, conn):
    _write_transcript(root, "s1", [_user("auth?"), _recall(("project", 999))])
    assert contrast.run(conn, root, cfg=_CFG, call=_fake_caller([])) == []


def test_never_changed_memories_are_listed(conn):
    for i, v in enumerate(("no_effect", "redundant")):
        conn.execute("INSERT INTO contrast_results (session_id, prompt_hash, scope, memory_id, "
                     "a_score, b_score, verdict) VALUES (?, ?, 'project', 7, 0, 0, ?)",
                     (f"s{i}", "h", v))
    assert "never changed an answer (>=2 samples): #7 x2" in contrast.format_summary(conn)


def test_cli_without_models_configured_errors(root, monkeypatch):
    (root / ".memguard" / "config.yaml").write_text("contrast:\n  judge: ''\n", encoding="utf-8")
    res = CliRunner().invoke(cli, ["contrast"])
    assert res.exit_code != 0
    assert "contrast.generator and contrast.judge" in res.output
