"""WP6 stage 2: ROI loop — transcript mining, idempotent scans, aggregates.

Transcripts are synthetic JSONL in the shape Claude Code writes (attachment
entries for hook injections, assistant entries for usage signals); the fake
home fixture keeps everything offline and isolated.
"""

from __future__ import annotations

import json

from click.testing import CliRunner

from memguard import memory as mem
from memguard import roi
from memguard.cli import cli

_CFG = {"embedding": {"provider": "none"}}


def _attachment(*item_lines):
    block = ("<memguard-recall>Possibly relevant memory:\n"
             + "\n".join(item_lines) + "\n</memguard-recall>")
    return json.dumps({"type": "attachment",
                       "attachment": {"type": "hook_success",
                                      "hookEvent": "UserPromptSubmit",
                                      "content": block}})


def _assistant_text(text):
    return json.dumps({"type": "assistant",
                       "message": {"role": "assistant",
                                   "content": [{"type": "text", "text": text}]}})


def _assistant_get(mid, scope=None):
    args = {"id": mid}
    if scope:
        args["scope"] = scope
    return json.dumps({"type": "assistant",
                       "message": {"content": [{"type": "tool_use",
                                                "name": "mcp__memguard__memory_get",
                                                "input": args}]}})


def _resolver(mapping):
    return lambda scope, mid: mapping.get((scope, mid))


# --- transcript location ----------------------------------------------------- #

def test_transcript_dir_munges_path(root, fake_home):
    tdir = roi.transcript_dir(root)
    assert tdir.parent == fake_home / ".claude" / "projects"
    assert tdir.name == "".join(c if c.isalnum() or c == "-" else "-" for c in str(root))


def test_claude_config_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "custom"))
    assert roi.claude_projects_dir() == tmp_path / "custom" / "projects"


# --- parsing ------------------------------------------------------------------ #

def test_parse_memory_get_is_strong_signal():
    lines = [_attachment("- #5 [bugfix] Path.glob snippet... -> memory_get(5)"),
             _assistant_get(5)]
    out = roi.parse_transcript(lines, _resolver({}))
    assert out[("project", 5)]["used"] == 2
    assert out[("project", 5)]["injected"] == 1
    assert out[("project", 5)]["tokens"] > 0


def test_parse_content_overlap_is_weak_signal():
    content = "doctor reuses bootstrap detection paths validation registration"
    lines = [_attachment("- #1 [decision] doctor reuses bootstrap... -> memory_get(1)"),
             _assistant_text("I checked how doctor reuses the bootstrap detection "
                             "and validation of registration paths before editing.")]
    out = roi.parse_transcript(lines, _resolver({("project", 1): content}))
    assert out[("project", 1)]["used"] == 1


def test_parse_no_signal_means_wasted():
    lines = [_attachment("- #7 [decision] something specific enough"),
             _assistant_text("totally unrelated reply about css styling")]
    out = roi.parse_transcript(lines, _resolver({("project", 7): "very distinctive "
                                                 "sqlalchemy sessionmaker configuration"}))
    assert out[("project", 7)]["used"] == 0


def test_parse_user_scope_and_old_format_lines():
    lines = [_attachment("- [user] #2 [preference] short user note",
                         "- [decision] pre-0.3.0 line without an id"),
             _assistant_get(2, scope="user")]
    out = roi.parse_transcript(lines, _resolver({}))
    assert list(out) == [("user", 2)]
    assert out[("user", 2)]["used"] == 2


def test_parse_survives_garbage_lines():
    lines = ["not json at all", json.dumps(["a", "list"]),
             _attachment("- #3 [pattern] resilient parsing entry")]
    out = roi.parse_transcript(lines, _resolver({}))
    assert out[("project", 3)]["used"] == 0


# --- scanning ------------------------------------------------------------------ #

def _tdir(root):
    d = roi.transcript_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_scan_project_upserts_and_skips_unchanged(root, conn):
    tdir = _tdir(root)
    f = tdir / "s1.jsonl"
    f.write_text(_attachment("- #4 [decision] scan me entry") + "\n", encoding="utf-8")
    assert roi.scan_project(conn, root, resolve_content=_resolver({})) == (1, 0)
    rows = conn.execute("SELECT * FROM recall_roi").fetchall()
    assert len(rows) == 1 and rows[0]["session_id"] == "s1" and rows[0]["used"] == 0
    # unchanged size -> skipped
    assert roi.scan_project(conn, root, resolve_content=_resolver({})) == (0, 1)
    # session grew (agent used the memory) -> rescanned, row replaced
    with f.open("a", encoding="utf-8") as fh:
        fh.write(_assistant_get(4) + "\n")
    assert roi.scan_project(conn, root, resolve_content=_resolver({})) == (1, 0)
    rows = conn.execute("SELECT * FROM recall_roi").fetchall()
    assert len(rows) == 1 and rows[0]["used"] == 2


def test_scan_project_without_transcripts_is_quiet(root, conn):
    assert roi.scan_project(conn, root) == (0, 0)


# --- aggregates ------------------------------------------------------------------ #

def _seed_roi(conn, mid, sessions, *, used=0, tokens=20, scope="project"):
    for i in range(sessions):
        conn.execute(
            "INSERT INTO recall_roi (session_id, scope, memory_id, injected, used, tokens) "
            "VALUES (?, ?, ?, 1, ?, ?)", (f"s{mid}-{i}", scope, mid, used, tokens))
    conn.commit()


def test_zero_roi_needs_min_injections_and_no_use(conn):
    _seed_roi(conn, 1, 3, used=0)      # dead: 3 injections, never used
    _seed_roi(conn, 2, 3, used=2)      # alive: used
    _seed_roi(conn, 3, 2, used=0)      # too early to judge
    assert roi.zero_roi(conn, 3) == {("project", 1)}


def test_zero_roi_memories_returns_full_rows_for_dead_ids(conn, cfg):
    mem.add_memory(conn, "the wasted entry about caching layers", cfg=cfg, embed=False)
    mem.add_memory(conn, "the useful entry about auth flows", cfg=cfg, embed=False)
    _seed_roi(conn, 1, 3, used=0)   # dead
    _seed_roi(conn, 2, 3, used=2)   # alive
    rows = roi.zero_roi_memories(conn, 3)
    assert [r["id"] for r in rows] == [1]
    assert "caching layers" in rows[0]["content"]


def test_zero_roi_memories_empty_when_nothing_dead(conn, cfg):
    mem.add_memory(conn, "a fine entry", cfg=cfg, embed=False)
    _seed_roi(conn, 1, 3, used=1)
    assert roi.zero_roi_memories(conn, 3) == []


def test_zero_roi_memories_filters_by_scope(conn, cfg):
    mem.add_memory(conn, "project-scope dead entry", cfg=cfg, embed=False)
    _seed_roi(conn, 1, 3, used=0, scope="user")
    assert roi.zero_roi_memories(conn, 3, scope="project") == []
    assert [r["id"] for r in roi.zero_roi_memories(conn, 3, scope="user")] == [1]


def test_format_summary_lists_dead_and_used(conn, cfg):
    mem.add_memory(conn, "the wasted entry about caching layers", cfg=cfg, embed=False)
    mem.add_memory(conn, "the useful entry about auth flows", cfg=cfg, embed=False)
    _seed_roi(conn, 1, 2, used=0, tokens=50)
    _seed_roi(conn, 2, 3, used=2, tokens=15)
    text = roi.format_summary(conn)
    assert "never used" in text and "#1" in text and "~100 tokens" in text
    assert "fetched by id" in text and "#2 in 3/3" in text


def test_format_summary_empty(conn):
    assert "no scanned injections" in roi.format_summary(conn)


# --- CLI + report ------------------------------------------------------------------ #

def test_cli_roi_scans_and_reports(root, conn):
    tdir = _tdir(root)
    (tdir / "s9.jsonl").write_text(
        _attachment("- #4 [decision] cli scan entry") + "\n", encoding="utf-8")
    r = CliRunner(mix_stderr=False).invoke(cli, ["roi"], catch_exceptions=False)
    assert r.exit_code == 0
    assert "scanned 1 transcript(s)" in r.stdout and "Recall ROI:" in r.stdout


def test_cli_roi_without_transcripts_errors(root):
    r = CliRunner(mix_stderr=False).invoke(cli, ["roi"])
    assert r.exit_code != 0 and "no Claude Code transcripts" in r.stderr


def test_report_includes_roi_section_when_scanned(root, conn, cfg):
    from memguard.report import build_report
    _seed_roi(conn, 1, 2, used=0)
    assert "Recall ROI" in build_report(conn, root)


def test_report_omits_roi_section_when_empty(root, conn):
    from memguard.report import build_report
    assert "Recall ROI" not in build_report(conn, root)


# --- work-state extraction (PreCompact) --------------------------------------- #

def _user(text, ts=None):
    d = {"type": "user", "message": {"role": "user", "content": text}}
    if ts:
        d["timestamp"] = ts
    return json.dumps(d)


def _assistant_edit(tool, file_path):
    return json.dumps({"type": "assistant",
                       "message": {"content": [{"type": "tool_use", "name": tool,
                                                "input": {"file_path": file_path}}]}})


def test_work_state_takes_last_real_prompt_and_recent_files():
    lines = [_user("first task", ts="2026-07-14T10:00:00.000Z"),
             _assistant_edit("Edit", "a.py"),
             _user("<command-name>/clear</command-name>"),
             _user("Caveat: the messages below were generated..."),
             _user("actual latest task: fix the parser"),
             _assistant_edit("Write", "b.py"),
             _assistant_edit("Edit", "a.py")]  # re-edit moves a.py to the end
    st = roi.work_state(lines)
    assert st["last_prompt"] == "actual latest task: fix the parser"
    assert st["files"] == ["b.py", "a.py"]
    assert st["started_at"] == "2026-07-14T10:00:00.000Z"


def test_work_state_handles_block_content_and_garbage():
    prompt = json.dumps({"type": "user",
                         "message": {"content": [{"type": "text", "text": "block prompt"},
                                                 {"type": "tool_result", "content": "x"}]}})
    st = roi.work_state(["garbage", prompt])
    assert st["last_prompt"] == "block prompt"
    assert st["files"] == [] and st["started_at"] == ""


# --- the anchor channel rides a tool_result, not an attachment --------------

def _anchor_blocking_error(*item_lines):
    """How Claude Code really delivers the PostToolUse anchor block: exit 2
    becomes a `hook_blocking_error` attachment, text nested in blockingError."""
    block = ("[python -m memguard hook post-tool-use]: <memguard-anchor>The edit to "
             "memguard/db.py went through. Memory anchored to this file:\n"
             + "\n".join(item_lines) + "\n</memguard-anchor>")
    return json.dumps({"type": "attachment",
                       "attachment": {"type": "hook_blocking_error",
                                      "hookName": "PostToolUse:Edit",
                                      "hookEvent": "PostToolUse",
                                      "blockingError": {"blockingError": block}}})


def _anchor_tool_result(*item_lines):
    block = ("<memguard-anchor>The edit to src/db.py went through. Memory "
             "anchored to this file:\n" + "\n".join(item_lines) + "\n</memguard-anchor>")
    return json.dumps({"type": "user",
                       "message": {"role": "user",
                                   "content": [{"type": "tool_result", "is_error": True,
                                                "content": block}]}})


def test_a_block_echoed_by_a_tool_result_is_not_an_injection():
    """A command that prints a memguard block (a diagnostic, a replayed hook)
    is an echo. Counting it charged the memory for tokens nobody injected —
    every block ever seen on this path in real transcripts was an echo."""
    lines = [_anchor_tool_result("- #7 [bugfix] pool_size must stay 1"),
             _assistant_text("keeping pool_size at 1 as recorded")]
    assert roi.parse_transcript(lines, lambda _s, _m: "pool_size must stay 1") == {}


def test_user_prompt_quoting_a_block_is_not_an_injection():
    """A prompt that pastes a memguard block must not inflate the cost side."""
    quoted = json.dumps({"type": "user", "message": {
        "role": "user",
        "content": "look at <memguard-recall>\n- #7 [decision] x\n</memguard-recall>"}})
    assert roi.parse_transcript([quoted], lambda _s, _m: "x") == {}


def test_parse_counts_anchor_injections_from_blocking_errors():
    """The shape the anchor channel actually arrives in. Reading only
    `attachment.content` made it invisible to ROI for its whole first month."""
    lines = [_anchor_blocking_error("- #7 [failure] pool_size must stay 1"),
             _assistant_get(7)]
    out = roi.parse_transcript(lines, _resolver({}))
    assert out[("project", 7)]["injected"] == 1
    assert out[("project", 7)]["by_channel"]["anchor"]["injected"] == 1
    assert out[("project", 7)]["used"] == 2


def test_bare_string_blocking_error_is_read_too():
    entry = json.loads(_anchor_blocking_error("- #3 [bugfix] flat error shape"))
    entry["attachment"]["blockingError"] = \
        entry["attachment"]["blockingError"]["blockingError"]
    out = roi.parse_transcript([json.dumps(entry)], _resolver({}))
    assert out[("project", 3)]["by_channel"]["anchor"]["injected"] == 1


def _session_index(*item_lines):
    """The bare `<memguard>` session-start block — no suffix on the tag."""
    block = ("<memguard>2 new memories since your last session here:\n"
             + "\n".join(item_lines) + "\n</memguard>")
    return json.dumps({"type": "attachment",
                       "attachment": {"type": "hook_success",
                                      "hookEvent": "SessionStart",
                                      "content": block}})


def test_parse_counts_the_session_start_index_as_its_own_channel():
    lines = [_session_index("- #8 [decision] we use postgres"), _assistant_get(8)]
    out = roi.parse_transcript(lines, _resolver({}))
    assert out[("project", 8)]["by_channel"]["session"]["injected"] == 1
    assert out[("project", 8)]["used"] == 2


def test_block_tags_do_not_pair_across_channels():
    """The closing tag is a backreference, so a bare opener cannot swallow the
    text up to some other channel's closer."""
    mixed = json.dumps({"type": "attachment", "attachment": {
        "content": "<memguard>\n- #1 [decision] index line\n</memguard>\n"
                   "<memguard-recall>\n- #2 [decision] recall line\n</memguard-recall>"}})
    out = roi.parse_transcript([mixed], _resolver({}))
    assert list(out[("project", 1)]["by_channel"]) == ["session"]
    assert list(out[("project", 2)]["by_channel"]) == ["recall"]


# --- channel split ----------------------------------------------------------- #

def test_parse_splits_the_two_channels_of_one_memory():
    """Same memory, both channels, one session: the totals stay whole and the
    breakdown says which path delivered what."""
    lines = [_attachment("- #7 [bugfix] pool_size must stay 1"),
             _anchor_blocking_error("- #7 [bugfix] pool_size must stay 1")]
    rec = roi.parse_transcript(lines, _resolver({}))[("project", 7)]
    assert rec["injected"] == 2
    assert rec["by_channel"]["recall"]["injected"] == 1
    assert rec["by_channel"]["anchor"]["injected"] == 1
    assert (rec["by_channel"]["recall"]["tokens"]
            + rec["by_channel"]["anchor"]["tokens"] == rec["tokens"])


def test_scan_writes_one_row_per_channel(root, conn):
    tdir = _tdir(root)
    (tdir / "s9.jsonl").write_text(
        _attachment("- #4 [decision] scan me entry") + "\n"
        + _anchor_blocking_error("- #4 [decision] scan me entry") + "\n"
        + _anchor_blocking_error("- #5 [failure] only the anchor channel") + "\n",
        encoding="utf-8")
    assert roi.scan_project(conn, root, resolve_content=_resolver({})) == (1, 0)
    rows = {(r["memory_id"], r["channel"]): r["injected"]
            for r in conn.execute("SELECT * FROM recall_roi")}
    assert rows == {(4, "recall"): 1, (4, "anchor"): 1, (5, "anchor"): 1}
    chans = {c["channel"]: c for c in roi.channel_rows(conn)}
    assert chans["anchor"]["injected"] == 2 and chans["anchor"]["memories"] == 2
    assert chans["recall"]["injected"] == 1


def test_format_summary_breaks_down_by_channel(root, conn):
    tdir = _tdir(root)
    (tdir / "s10.jsonl").write_text(
        _anchor_blocking_error("- #4 [failure] anchored dead end") + "\n"
        + _attachment("- #5 [decision] recalled by prompt") + "\n", encoding="utf-8")
    roi.scan_project(conn, root, resolve_content=_resolver({}))
    text = roi.format_summary(conn)
    assert "by channel:" in text and "anchor" in text and "recall" in text


def test_summary_hides_the_breakdown_when_one_channel_did_everything(root, conn):
    tdir = _tdir(root)
    (tdir / "s11.jsonl").write_text(
        _attachment("- #4 [decision] the only channel here") + "\n", encoding="utf-8")
    roi.scan_project(conn, root, resolve_content=_resolver({}))
    assert "by channel:" not in roi.format_summary(conn)


# --- the gate channel, misses and gate outcomes ------------------------------

_GATE = ("PreToolUse:Edit hook error: [python -m memguard hook pre-tool-use]: "
         "<memguard-gate>Edit to a.py held back once:\n"
         "- #9 [failure] how to cache -> deadlocks\n</memguard-gate>")


def _edit_use(use_id, file_path, new="x"):
    return json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": use_id, "name": "Edit",
         "input": {"file_path": file_path, "old_string": "a", "new_string": new}}]}})


def _result(use_id, text, is_error=False):
    return json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": use_id, "content": text,
         "is_error": is_error}]}})


def _search_use(use_id, **args):
    return json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": use_id, "name": "mcp__memguard__memory_query",
         "input": args}]}})


def _prompt(text):
    return json.dumps({"type": "user", "message": {"content": text}})


def test_gate_refusal_is_counted_from_the_refused_tools_error_result():
    lines = [_edit_use("t1", "a.py"), _result("t1", _GATE, is_error=True)]
    out = roi.parse_transcript(lines, _resolver({}))
    assert out[("project", 9)]["by_channel"] == {"gate": {
        "injected": 1, "tokens": out[("project", 9)]["tokens"]}}


def test_a_printed_gate_block_is_an_echo_not_a_delivery():
    """Same text, wrong origin: a command's output, not a hook refusal."""
    printed = _GATE.split(": ", 2)[2]
    lines = [_result("t1", printed), _result("t2", _GATE, is_error=False)]
    assert roi.parse_transcript(lines, _resolver({})) == {}


def test_misses_lists_empty_searches_and_undelivered_fetches():
    lines = [_prompt("why does the pool deadlock?"),
             _attachment("- #5 [bugfix] delivered already"),
             _search_use("s1", query="pool deadlock WAL"),
             _result("s1", "No matching memories."),
             _search_use("s2", query="jwt auth"),
             _result("s2", "- [decision] (#3) auth uses JWT"),
             _search_use("s3", id=5),
             _search_use("s4", id=8)]
    assert roi.misses(lines) == [
        {"kind": "empty", "query": "pool deadlock WAL", "prompt": "why does the pool deadlock?"},
        {"kind": "fetch", "scope": "project", "memory_id": 8,
         "prompt": "why does the pool deadlock?"}]


def test_gate_outcomes_tell_a_repeated_edit_from_a_revised_or_dropped_one():
    lines = [_edit_use("t1", "a.py"), _result("t1", _GATE, is_error=True),
             _edit_use("t2", "a.py"),                       # the same edit again
             _edit_use("t3", "b.py"), _result("t3", _GATE, is_error=True),
             _edit_use("t4", "b.py", new="something else"),  # a different one
             _edit_use("t5", "c.py"), _result("t5", _GATE, is_error=True)]
    assert [(g["file"], g["outcome"]) for g in roi.gate_outcomes(lines)] == [
        ("a.py", "repeated"), ("b.py", "revised"), ("c.py", "abandoned")]
    assert roi.gate_outcomes(lines)[0]["memory_ids"] == [9]


def test_cli_roi_misses_reads_the_transcripts(root, conn, fake_home):
    from click.testing import CliRunner

    from memguard.cli import cli
    tdir = roi.transcript_dir(root)
    tdir.mkdir(parents=True)
    (tdir / "s.jsonl").write_text("\n".join([
        _search_use("s1", query="pool deadlock WAL"), _result("s1", "No matching memories."),
        _edit_use("t1", "a.py"), _result("t1", _GATE, is_error=True)]), encoding="utf-8")
    r = CliRunner().invoke(cli, ["roi", "--misses"])
    assert r.exit_code == 0
    assert "found nothing: 1" in r.output and "pool deadlock WAL" in r.output
    assert "gate refusals: 1" in r.output and "abandoned" in r.output


def test_a_sibling_edit_from_the_same_batch_does_not_hide_the_repeat():
    lines = [_edit_use("t1", "a.py"), _result("t1", _GATE, is_error=True),
             _edit_use("t2", "a.py", new="the other edit of that batch"),
             _edit_use("t3", "a.py")]
    assert [g["outcome"] for g in roi.gate_outcomes(lines)] == ["repeated"]


def test_a_memory_the_gate_pointed_at_is_not_a_missed_delivery():
    lines = [_edit_use("t1", "a.py"), _result("t1", _GATE, is_error=True),
             _search_use("s1", id=9)]
    assert roi.misses(lines) == []
