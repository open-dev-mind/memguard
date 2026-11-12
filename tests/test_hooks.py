"""Hook dispatcher: exit codes, context injection, recall economy, fail-open."""

from __future__ import annotations

import json

from memguard import db, memory, rules
from memguard import hooks as hooks_mod
from memguard import scopes as scopes_mod
from memguard.embed import EmbedError
from memguard.hooks import handle_hook


def _seed(conn, cfg, *facts):
    for f in facts:
        memory.add_memory(conn, f, "decision", cfg=cfg, embed=False)


def _set_vec(conn, mid, vec):
    conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                 (db.vec_to_blob(vec), mid))
    conn.commit()


def _write_cfg(root, text):
    (root / db.DIR_NAME / "config.yaml").write_text(text, encoding="utf-8")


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
    assert "memory_query" in out and "postgres" in out
    from memguard.tokens import count_tokens
    assert count_tokens(out) < 300  # micro-index, not a dump


def test_session_start_silent_on_empty_memory(root, conn):
    code, out, _err = handle_hook("session-start", {"cwd": str(root)})
    assert code == 0 and out == ""


def test_session_start_silent_without_project(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMGUARD_ROOT", raising=False)
    code, out, _err = handle_hook("session-start", {"cwd": str(tmp_path)})
    assert code == 0 and out == ""


# --- WP7/K1: per-client delta at SessionStart -------------------------------- #

def test_session_start_delta_reports_no_new_on_repeat(root, conn, cfg):
    _seed(conn, cfg, "we use postgres")
    first = handle_hook("session-start", {"cwd": str(root)})[1]
    assert "postgres" in first
    second = handle_hook("session-start", {"cwd": str(root)})[1]
    assert "postgres" not in second and "none new since your last session" in second


def test_session_start_delta_shows_only_new_memories(root, conn, cfg):
    _seed(conn, cfg, "we use postgres")
    handle_hook("session-start", {"cwd": str(root)})  # first call: full index
    _seed(conn, cfg, "endpoints return json")
    out = handle_hook("session-start", {"cwd": str(root)})[1]
    assert "endpoints return json" in out and "postgres" not in out


def test_session_start_lines_carry_ids_for_both_paths(root, conn, cfg):
    """Without `#id` this channel is invisible to ROI (question #11) — and the
    agent cannot fetch the one memory it is told about without searching again."""
    import re
    _seed(conn, cfg, "we use postgres")
    first = handle_hook("session-start", {"cwd": str(root)})[1]
    assert re.search(r"^- #\d+ \[\w+\] we use postgres", first, re.M)
    _seed(conn, cfg, "endpoints return json")
    delta = handle_hook("session-start", {"cwd": str(root)})[1]
    assert re.search(r"^- #\d+ \[\w+\] endpoints return json", delta, re.M)


def test_session_start_delta_is_per_client(root, conn, cfg):
    _seed(conn, cfg, "we use postgres")
    handle_hook("session-start", {"cwd": str(root)}, client="claude")
    # a different client has never seen anything yet -> still gets the full index
    out = handle_hook("session-start", {"cwd": str(root)}, client="cline")[1]
    assert "postgres" in out


def test_session_start_delta_skips_unchanged_handoff(root, conn):
    from memguard import worklog
    worklog.set_handoff(conn, next_step="do the thing")
    first = handle_hook("session-start", {"cwd": str(root)})[1]
    assert "do the thing" in first
    second = handle_hook("session-start", {"cwd": str(root)})[1]
    assert "do the thing" not in second
    worklog.set_handoff(conn, next_step="do the other thing")
    third = handle_hook("session-start", {"cwd": str(root)})[1]
    assert "do the other thing" in third


def test_session_start_first_call_gives_full_index_despite_handoff(root, conn, cfg):
    # regression: worklog_index() runs before session_index() at session-start
    # and (when a handoff exists) writes its OWN watermark row first, with
    # last_memory_id still NULL - session_index() must not mistake that row
    # for "this client has already seen the memory index"
    from memguard import worklog
    worklog.set_handoff(conn, next_step="do the thing")
    _seed(conn, cfg, "we use postgres")
    out = handle_hook("session-start", {"cwd": str(root)})[1]
    assert "do the thing" in out
    assert "This project has" in out and "Recent/most used" in out
    assert "new memories since your last session" not in out


def test_session_start_delta_can_be_disabled(root, conn, cfg):
    _write_cfg(root, "session_start:\n  delta: false\n")
    _seed(conn, cfg, "we use postgres")
    handle_hook("session-start", {"cwd": str(root)})
    out = handle_hook("session-start", {"cwd": str(root)})[1]
    assert "postgres" in out  # delta off -> full index every time, as before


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


# --- WP7/K2: skip recall for confirmation-only prompts ----------------------- #

def test_recall_skips_confirmation_only_prompt_past_min_chars(root, conn, cfg):
    _seed(conn, cfg, "auth uses JWT")
    prompt = "ok, dzieki, kontynuuj"  # 21 chars: past min_prompt_chars (12)
    assert len(prompt) > 12
    assert handle_hook("user-prompt-submit", {"cwd": str(root), "prompt": prompt})[1] == ""


def test_recall_does_not_skip_confirmation_word_inside_a_real_question(root, conn, cfg):
    _seed(conn, cfg, "auth uses JWT tokens, not sessions")
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "ok, how does auth work here?"})[1]
    assert "JWT" in out


def test_recall_confirmation_skip_can_be_disabled(root, conn, cfg, monkeypatch):
    _write_cfg(root, "recall:\n  mode: vector\n  min_score: 0.1\n"
                     "  skip_confirmations: false\n")
    _seed(conn, cfg, "auth uses JWT")
    _set_vec(conn, 1, [1.0, 0.0])
    monkeypatch.setattr(scopes_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    prompt = "ok, dzieki, kontynuuj"
    out = handle_hook("user-prompt-submit", {"cwd": str(root), "prompt": prompt})[1]
    assert "JWT" in out


def test_recall_pointer_style_shrinks_oversized_memory(root, conn, cfg):
    from memguard.tokens import count_tokens
    long = "budget test " + "x" * 4000
    _seed(conn, cfg, long)
    code, out, _err = handle_hook(
        "user-prompt-submit", {"cwd": str(root), "prompt": "budget test please"})
    assert code == 0 and "-> memory_query(1)" in out
    assert count_tokens(out) < 120  # a pointer, not the 4000-char dump


def test_recall_full_style_respects_token_budget(root, conn, cfg):
    _write_cfg(root, "recall:\n  style: full\n")
    long = "budget test " + "x" * 4000
    _seed(conn, cfg, long)
    code, out, _err = handle_hook(
        "user-prompt-submit", {"cwd": str(root), "prompt": "budget test please"})
    assert code == 0 and out == ""  # single oversized memory cannot fit -> silence


def test_recall_pointer_style_keeps_short_memory_inline(root, conn, cfg):
    _seed(conn, cfg, "auth uses JWT tokens, not sessions")
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "how does auth work here?"})[1]
    assert "JWT tokens, not sessions" in out and "memory_get(" not in out


def test_recall_dedup_skips_already_injected_this_session(root, conn, cfg):
    _seed(conn, cfg, "auth uses JWT tokens, not sessions")
    payload = {"cwd": str(root), "prompt": "how does auth work here?", "session_id": "s1"}
    assert "JWT" in handle_hook("user-prompt-submit", payload)[1]
    assert handle_hook("user-prompt-submit", payload)[1] == ""  # same session: silence
    other = dict(payload, session_id="s2")
    assert "JWT" in handle_hook("user-prompt-submit", other)[1]  # new session: injected


def test_recall_no_session_id_no_dedup(root, conn, cfg):
    _seed(conn, cfg, "auth uses JWT tokens, not sessions")
    payload = {"cwd": str(root), "prompt": "how does auth work here?"}
    assert "JWT" in handle_hook("user-prompt-submit", payload)[1]
    assert "JWT" in handle_hook("user-prompt-submit", payload)[1]


def test_vector_recall_injects_only_above_threshold(root, conn, cfg, monkeypatch):
    _seed(conn, cfg, "auth uses JWT tokens for everything",
          "frontend styling uses tailwind")
    _set_vec(conn, 1, [1.0, 0.0])
    _set_vec(conn, 2, [0.0, 1.0])
    _write_cfg(root, "recall:\n  mode: vector\n  min_score: 0.5\n")
    monkeypatch.setattr(scopes_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "tell me about authentication"})[1]
    assert "JWT" in out and "tailwind" not in out


def test_vector_recall_silent_below_threshold(root, conn, cfg, monkeypatch):
    _seed(conn, cfg, "auth uses JWT tokens for everything")
    _set_vec(conn, 1, [1.0, 0.0])
    _write_cfg(root, "recall:\n  mode: vector\n  min_score: 0.9\n")
    monkeypatch.setattr(scopes_mod, "embed_texts",
                        lambda texts, **kw: [[0.7071, 0.7071]])  # cosine ~0.71 < 0.9
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "tell me about authentication"})[1]
    assert out == ""


def test_explicit_vector_mode_prefers_silence_over_fts_fallback(root, conn, cfg, monkeypatch):
    _seed(conn, cfg, "auth uses JWT tokens, not sessions")
    _write_cfg(root, "recall:\n  mode: vector\n")

    def _boom(texts, **kw):
        raise EmbedError("api down")

    monkeypatch.setattr(scopes_mod, "embed_texts", _boom)
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "how does auth work here?"})[1]
    assert out == ""


def _seed_dead_roi(conn, mid, sessions=3):
    for i in range(sessions):
        conn.execute(
            "INSERT INTO recall_roi (session_id, scope, memory_id, injected, used, tokens) "
            "VALUES (?, 'project', ?, 1, 0, 20)", (f"dead-{i}", mid))
    conn.commit()


def test_vector_recall_penalizes_zero_roi_memory(root, conn, cfg, monkeypatch):
    _seed(conn, cfg, "auth uses JWT tokens for everything")
    _set_vec(conn, 1, [1.0, 0.0])
    _seed_dead_roi(conn, 1)  # injected 3x, never used
    _write_cfg(root, "recall:\n  mode: vector\n  min_score: 0.5\n")
    # score 0.52: above min_score, but below min_score + penalty (0.55)
    monkeypatch.setattr(scopes_mod, "embed_texts",
                        lambda texts, **kw: [[0.52, 0.8542]])
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "tell me about authentication"})[1]
    assert out == ""
    # a strong hit clears the raised bar even for a zero-ROI memory
    monkeypatch.setattr(scopes_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "tell me about authentication"})[1]
    assert "JWT" in out


def test_roi_penalty_can_be_disabled(root, conn, cfg, monkeypatch):
    _seed(conn, cfg, "auth uses JWT tokens for everything")
    _set_vec(conn, 1, [1.0, 0.0])
    _seed_dead_roi(conn, 1)
    _write_cfg(root, "recall:\n  mode: vector\n  min_score: 0.5\nroi:\n  enabled: false\n")
    monkeypatch.setattr(scopes_mod, "embed_texts",
                        lambda texts, **kw: [[0.52, 0.8542]])
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "tell me about authentication"})[1]
    assert "JWT" in out


# --- WP7/K3: budget-aware packing + redundancy pruning ---------------------- #

def test_recall_budget_packing_skips_giant_hit_for_two_smaller_ones(root, conn, cfg, monkeypatch):
    _write_cfg(root, "recall:\n  mode: vector\n  min_score: 0.1\n  style: full\n"
                     "  budget_tokens: 200\n  limit: 3\n")
    _seed(conn, cfg, "x" * 1800, "postgres storage note", "tailwind styling note")
    _set_vec(conn, 1, [1.0, 0.0, 0.0])   # top score, but far too big for the budget
    _set_vec(conn, 2, [0.5, 0.5, 0.0])
    _set_vec(conn, 3, [0.4, 0.4, 0.2])
    monkeypatch.setattr(scopes_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0, 0.0]])
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "tell me storage details"})[1]
    # old behaviour (break on first overflow) would have gone silent here -
    # the giant top hit is skipped instead of blocking the two that fit
    assert "postgres storage note" in out and "tailwind styling note" in out
    assert "x" * 50 not in out


def test_recall_redundancy_pruning_drops_near_duplicate_hit(root, conn, cfg, monkeypatch):
    _write_cfg(root, "recall:\n  mode: vector\n  min_score: 0.1\n  style: full\n")
    _seed(conn, cfg,
         "auth uses JWT tokens for authentication and sessions handling here",
         "auth uses JWT tokens for authentication and cookies handling here",
         "frontend uses tailwind for styling only")
    _set_vec(conn, 1, [1.0, 0.0, 0.0])
    _set_vec(conn, 2, [0.95, 0.05, 0.0])  # near-duplicate wording, slightly lower score
    _set_vec(conn, 3, [0.3, 0.3, 0.3])
    monkeypatch.setattr(scopes_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0, 0.0]])
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "how does auth and styling work"})[1]
    assert "sessions handling" in out       # the higher-scored of the pair is kept
    assert "cookies handling" not in out    # its near-duplicate is dropped, not budget-worthy
    assert "tailwind" in out                # the unrelated hit is unaffected


def test_recall_redundancy_threshold_configurable(root, conn, cfg, monkeypatch):
    _write_cfg(root, "recall:\n  mode: vector\n  min_score: 0.1\n  style: full\n"
                     "  redundancy_threshold: 0.99\n")
    _seed(conn, cfg,
         "auth uses JWT tokens for authentication and sessions handling here",
         "auth uses JWT tokens for authentication and cookies handling here")
    _set_vec(conn, 1, [1.0, 0.0, 0.0])
    _set_vec(conn, 2, [0.95, 0.05, 0.0])
    monkeypatch.setattr(scopes_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0, 0.0]])
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "how does auth work"})[1]
    assert "sessions handling" in out and "cookies handling" in out  # threshold raised: both kept


# --- WP7/K5: conditional reranking ------------------------------------------- #

def _seed_uncertain_pair(conn, cfg, root):
    # both hits land in the "uncertain zone" (min_score=0.35 pinned here,
    # margin=0.15 -> top1 < 0.50): cosine order is JWT(0.4) then cache(0.36)
    _write_cfg(root, "recall:\n  mode: vector\n  min_score: 0.35\n")
    _seed(conn, cfg, "auth uses JWT tokens for sessions", "cache invalidation strategy notes")
    _set_vec(conn, 1, [0.4, (1 - 0.4 ** 2) ** 0.5])
    _set_vec(conn, 2, [0.36, (1 - 0.36 ** 2) ** 0.5])


def test_rerank_fires_in_uncertain_zone_and_reorders_hits(root, conn, cfg, monkeypatch):
    _seed_uncertain_pair(conn, cfg, root)
    monkeypatch.setattr(scopes_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    # rerank sees hits in cosine order [JWT, cache] - flip it: cache wins
    monkeypatch.setattr(hooks_mod, "rerank", lambda prompt, passages, **kw: [0.1, 0.9])
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "tell me about caching and auth"})[1]
    assert "cache" in out and "JWT" in out
    assert out.index("cache") < out.index("JWT")  # reranked order, not cosine order


def test_rerank_skipped_when_top_hit_is_clearly_strong(root, conn, cfg, monkeypatch):
    _write_cfg(root, "recall:\n  mode: vector\n")
    _seed(conn, cfg, "auth uses JWT tokens for sessions")
    _set_vec(conn, 1, [1.0, 0.0])  # cosine 1.0, far above min_score+margin (0.50)
    monkeypatch.setattr(scopes_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    calls = []
    monkeypatch.setattr(hooks_mod, "rerank",
                        lambda prompt, passages, **kw: calls.append(1) or [1.0])
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "tell me about authentication"})[1]
    assert "JWT" in out
    assert calls == []  # never invoked - top hit was already trustworthy


def test_rerank_failure_falls_back_to_cosine_order(root, conn, cfg, monkeypatch):
    _seed_uncertain_pair(conn, cfg, root)
    monkeypatch.setattr(scopes_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])

    def _boom(prompt, passages, **kw):
        raise EmbedError("rerank api down")

    monkeypatch.setattr(hooks_mod, "rerank", _boom)
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "tell me about caching and auth"})[1]
    assert "JWT" in out and "cache" in out
    assert out.index("JWT") < out.index("cache")  # unchanged cosine order


def test_rerank_can_be_disabled(root, conn, cfg, monkeypatch):
    _write_cfg(root, "recall:\n  mode: vector\n  min_score: 0.35\n  rerank:\n    enabled: false\n")
    _seed(conn, cfg, "auth uses JWT tokens for sessions", "cache invalidation strategy notes")
    _set_vec(conn, 1, [0.4, (1 - 0.4 ** 2) ** 0.5])
    _set_vec(conn, 2, [0.36, (1 - 0.36 ** 2) ** 0.5])
    monkeypatch.setattr(scopes_mod, "embed_texts", lambda texts, **kw: [[1.0, 0.0]])
    calls = []
    monkeypatch.setattr(hooks_mod, "rerank",
                        lambda prompt, passages, **kw: calls.append(1) or [0.1, 0.9])
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "tell me about caching and auth"})[1]
    assert calls == []
    assert out.index("JWT") < out.index("cache")  # cosine order, rerank never ran


def test_auto_mode_falls_back_to_fts_on_embed_failure(root, conn, cfg, monkeypatch):
    _seed(conn, cfg, "auth uses JWT tokens, not sessions")

    def _boom(texts, **kw):
        raise EmbedError("api down")

    monkeypatch.setattr(scopes_mod, "embed_texts", _boom)
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "how does auth work here?"})[1]
    assert "JWT" in out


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


# --- pre-compact: handoff snapshot before compaction ------------------------- #

def _transcript(tmp_path, *lines, name="sess.jsonl"):
    import json as _json
    f = tmp_path / name
    rows = [_json.dumps({"type": "user", "timestamp": "2026-07-14T10:00:00.000Z",
                         "message": {"role": "user", "content": "napraw parser recallu"}}),
            _json.dumps({"type": "assistant",
                         "message": {"content": [{"type": "tool_use", "name": "Edit",
                                                  "input": {"file_path": "hooks.py"}}]}})]
    f.write_text("\n".join(rows + list(lines)) + "\n", encoding="utf-8")
    return f


def test_pre_compact_snapshots_into_empty_handoff(root, conn, tmp_path):
    from memguard import worklog
    f = _transcript(tmp_path)
    code, out, err = handle_hook("pre-compact",
                                 {"cwd": str(root), "transcript_path": str(f)})
    assert code == 0 and out == "" and "snapshot" in err
    row = worklog.get_handoff(conn)
    assert "napraw parser recallu" in row["progress"]
    assert "hooks.py" in row["progress"]
    assert row["goal"] is None  # only progress is auto-written


def test_pre_compact_never_overwrites_fresh_handoff(root, conn, tmp_path):
    from memguard import worklog
    worklog.set_handoff(conn, progress="agent wrote this during the session")
    f = _transcript(tmp_path)  # transcript started 2026-07-14, handoff is 'now'
    code, _out, err = handle_hook("pre-compact",
                                  {"cwd": str(root), "transcript_path": str(f)})
    assert code == 0 and err == ""
    assert worklog.get_handoff(conn)["progress"] == "agent wrote this during the session"


def test_pre_compact_replaces_stale_handoff_progress_keeps_goal(root, conn, tmp_path):
    from memguard import worklog
    worklog.set_handoff(conn, goal="wielki cel", progress="stare")
    conn.execute("UPDATE handoff SET updated_at = '2020-01-01 00:00:00'")
    conn.commit()
    f = _transcript(tmp_path)
    _code, _out, err = handle_hook("pre-compact",
                                   {"cwd": str(root), "transcript_path": str(f)})
    assert "snapshot" in err
    row = worklog.get_handoff(conn)
    assert row["goal"] == "wielki cel"
    assert "[pre-compact snapshot]" in row["progress"]


def test_pre_compact_can_be_disabled(root, conn, tmp_path):
    from memguard import worklog
    _write_cfg(root, "precompact:\n  enabled: false\n")
    f = _transcript(tmp_path)
    code, _out, err = handle_hook("pre-compact",
                                  {"cwd": str(root), "transcript_path": str(f)})
    assert code == 0 and err == ""
    assert worklog.get_handoff(conn) is None


def test_pre_compact_missing_transcript_is_quiet(root, conn):
    code, out, err = handle_hook("pre-compact",
                                 {"cwd": str(root), "session_id": "nope"})
    assert (code, out, err) == (0, "", "")


# --- /clear nudge ------------------------------------------------------------ #

def _big_transcript(tmp_path, size=2_000_000, name="t.jsonl"):
    f = tmp_path / name
    f.write_bytes(b"x" * size)
    return f


def test_clear_nudge_fires_once_per_session(root, conn, tmp_path):
    _write_cfg(root, "nudge:\n  transcript_mb: 1\n")
    f = _big_transcript(tmp_path)
    payload = {"cwd": str(root), "prompt": "keep working on the parser please",
               "session_id": "n1", "transcript_path": str(f)}
    out = handle_hook("user-prompt-submit", payload)[1]
    assert "<memguard-nudge>" in out and "/clear" in out
    assert handle_hook("user-prompt-submit", payload)[1] == ""  # once per session
    other = dict(payload, session_id="n2")
    assert "<memguard-nudge>" in handle_hook("user-prompt-submit", other)[1]


def test_clear_nudge_quiet_below_threshold_and_when_disabled(root, conn, tmp_path):
    f = _big_transcript(tmp_path, size=1000)
    payload = {"cwd": str(root), "prompt": "keep working on the parser please",
               "session_id": "n3", "transcript_path": str(f)}
    assert handle_hook("user-prompt-submit", payload)[1] == ""  # small transcript
    _write_cfg(root, "nudge:\n  enabled: false\n  transcript_mb: 0\n")
    assert handle_hook("user-prompt-submit", payload)[1] == ""  # disabled


def test_clear_nudge_coexists_with_recall(root, conn, cfg, tmp_path):
    _write_cfg(root, "nudge:\n  transcript_mb: 1\n")
    _seed(conn, cfg, "auth uses JWT tokens, not sessions")
    f = _big_transcript(tmp_path)
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "how does auth work here?",
                       "session_id": "n4", "transcript_path": str(f)})[1]
    assert "JWT" in out and "<memguard-nudge>" in out


# --- self-protection of the rules layer (built-in guard, config opt-out) ---

def test_pre_tool_use_blocks_rules_yaml_edit_by_default(root):
    code, _out, err = handle_hook("pre-tool-use",
                                  {"tool_name": "Edit", "cwd": str(root),
                                   "tool_input": {"file_path": str(
                                       root / db.DIR_NAME / "rules.yaml")}})
    assert code == 2 and "memguard-self-protection" in err


def test_pre_tool_use_allows_rules_yaml_edit_with_opt_out(root):
    _write_cfg(root, "rules:\n  allow_self_edit: true\n")
    code, _out, err = handle_hook("pre-tool-use",
                                  {"tool_name": "Edit", "cwd": str(root),
                                   "tool_input": {"file_path": str(
                                       root / db.DIR_NAME / "rules.yaml")}})
    assert code == 0 and err == ""


def test_block_verdict_survives_corrupt_db(root):
    """Reporting a rule fire into a corrupt DB must not turn BLOCK into ALLOW."""
    (root / db.DIR_NAME / db.DB_NAME).write_bytes(b"definitely not sqlite")
    rules.rules_path(root).write_text(
        "rules:\n  - id: secrets\n    type: block_paths\n    paths: ['.env']\n",
        encoding="utf-8")
    code, _out, err = handle_hook("pre-tool-use",
                                  {"tool_name": "Edit", "cwd": str(root),
                                   "tool_input": {"file_path": str(root / ".env")}})
    assert code == 2 and "secrets" in err


# --- heartbeat (consult #58 backlog item 2) ---------------------------------

def test_heartbeat_recorded_for_low_frequency_events(root, conn):
    handle_hook("session-start", {"cwd": str(root)})
    handle_hook("user-prompt-submit", {"cwd": str(root), "prompt": "does this get recalled"})
    rows = {r["event"]: r for r in conn.execute("SELECT * FROM hook_heartbeat").fetchall()}
    assert set(rows) == {"session-start", "user-prompt-submit"}
    assert rows["session-start"]["count"] == 1


def test_heartbeat_not_recorded_for_pre_tool_use(root, conn):
    """Deliberate: pre-tool-use fires on every guarded tool call and its
    latency is separately gated by doctor - it must not gain a DB write on
    every allowed call just to feed this diagnostic."""
    handle_hook("pre-tool-use",
               {"tool_name": "Edit", "cwd": str(root),
                "tool_input": {"file_path": str(root / "x.py")}})
    assert conn.execute("SELECT COUNT(*) AS n FROM hook_heartbeat").fetchone()["n"] == 0


def test_heartbeat_survives_corrupt_db(root):
    (root / db.DIR_NAME / db.DB_NAME).write_bytes(b"definitely not sqlite")
    code, _out, _err = handle_hook("session-start", {"cwd": str(root)})
    assert code == 0  # fail-open, same contract as _record_rule_fires


def test_heartbeat_increments_and_updates_client(root, conn):
    handle_hook("stop", {"cwd": str(root)})
    handle_hook("stop", {"cwd": str(root)}, client="kimi")
    rows = conn.execute("SELECT * FROM hook_heartbeat WHERE event = 'stop'").fetchall()
    clients = {r["client"] for r in rows}
    assert clients == {"", "kimi"}


# --- Kimi: first-prompt session block (SessionStart is observation-only there) ---

def test_kimi_first_prompt_carries_session_block_once(root, conn, cfg):
    _seed(conn, cfg, "we use postgres")
    payload = {"cwd": str(root), "prompt": "unrelated frontend styling",
               "session_id": "k1"}
    code, out, _err = handle_hook("user-prompt-submit", payload, client="kimi")
    assert code == 0 and "postgres" in out and "<memguard>" in out
    assert handle_hook("user-prompt-submit", payload, client="kimi")[1] == ""
    # a new session still fires (per-session dedup), but the client watermark
    # is unchanged since k1 - WP7/K1 delta mode reports "nothing new" instead
    # of repeating the same memory the client already saw
    other = dict(payload, session_id="k2")
    out2 = handle_hook("user-prompt-submit", other, client="kimi")[1]
    assert "postgres" not in out2 and "none new since your last session" in out2


def test_kimi_first_prompt_includes_worklog(root, conn):
    from memguard import worklog
    worklog.set_handoff(conn, goal="migrate auth")
    payload = {"cwd": str(root), "prompt": "hello there", "session_id": "k3"}
    out = handle_hook("user-prompt-submit", payload, client="kimi")[1]
    assert "<memguard-worklog>" in out and "migrate auth" in out


def test_kimi_greeting_never_fires_without_session_id(root, conn, cfg):
    _seed(conn, cfg, "we use postgres")
    out = handle_hook("user-prompt-submit",
                      {"cwd": str(root), "prompt": "unrelated frontend styling"},
                      client="kimi")[1]
    assert out == ""  # no session_id -> no greeting, or every prompt would carry it


def test_kimi_greeting_marks_session_even_when_quiet(root, conn):
    payload = {"cwd": str(root), "prompt": "hello there", "session_id": "k-empty"}
    assert handle_hook("user-prompt-submit", payload, client="kimi") == (0, "", "")
    assert memory.greeted(conn, "k-empty")  # checked once, never per prompt


def test_claude_path_has_no_first_prompt_block(root, conn, cfg):
    _seed(conn, cfg, "we use postgres")
    payload = {"cwd": str(root), "prompt": "unrelated frontend styling",
               "session_id": "c1"}
    assert handle_hook("user-prompt-submit", payload)[1] == ""  # client=None
    assert handle_hook("user-prompt-submit", payload, client="claude")[1] == ""


# --- Kimi payload shape: Edit/Write carry tool_input.path, not file_path -----

def test_kimi_path_field_blocks_secret_edit(root):
    rules.rules_path(root).write_text(
        "rules:\n  - id: secrets\n    type: block_paths\n    paths: ['.env']\n",
        encoding="utf-8")
    code, _out, err = handle_hook("pre-tool-use",
                                  {"tool_name": "Edit", "cwd": str(root),
                                   "tool_input": {"path": str(root / ".env")}})
    assert code == 2 and "secrets" in err


def test_kimi_path_field_self_protection(root):
    code, _out, err = handle_hook("pre-tool-use",
                                  {"tool_name": "Write", "cwd": str(root),
                                   "tool_input": {"path": str(
                                       root / db.DIR_NAME / "rules.yaml")}})
    assert code == 2 and "memguard-self-protection" in err


def test_kimi_path_field_runs_after_edit(root, monkeypatch):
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
    rules.rules_path(root).write_text(
        "rules:\n  - id: fmt\n    type: run_after_edit\n    glob: '*.py'\n"
        "    command: 'fmt {file}'\n",
        encoding="utf-8")
    code, _out, _err = handle_hook("post-tool-use",
                                   {"tool_name": "Write", "cwd": str(root),
                                    "tool_input": {"path": str(root / "x.py")}})
    assert code == 0 and str(root / "x.py") in ran["cmd"]


def test_unknown_tool_input_shape_fails_open(root):
    code, _out, _err = handle_hook("pre-tool-use",
                                   {"tool_name": "Edit", "cwd": str(root),
                                    "tool_input": {"weird": "shape"}})
    assert code == 0


# --- Kimi payloads carry no transcript_path: transcript features stay quiet ---

def test_pre_compact_no_transcript_no_session_is_quiet(root, conn):
    assert handle_hook("pre-compact", {"cwd": str(root)}) == (0, "", "")


def test_clear_nudge_quiet_without_transcript_path(root, conn):
    payload = {"cwd": str(root), "prompt": "keep working on the parser please",
               "session_id": "n5"}  # no transcript_path (Kimi shape)
    assert handle_hook("user-prompt-submit", payload)[1] == ""


# --- evidence trail: allowed calls are recorded too, and never enforce ---

def _actions(conn):
    return list(conn.execute("SELECT tool, decision, rule_id, target FROM action_log"))


def test_allowed_call_is_logged(root, conn):
    handle_hook("pre-tool-use", {"tool_name": "Bash", "cwd": str(root),
                                 "tool_input": {"command": "git status"}})
    rows = _actions(conn)
    assert len(rows) == 1
    assert (rows[0]["tool"], rows[0]["decision"]) == ("Bash", "allow")
    assert rows[0]["rule_id"] is None and rows[0]["target"] == "git status"


def test_blocked_call_is_logged_with_rule_id(root, conn):
    rules.rules_path(root).write_text(
        "rules:\n  - id: secrets\n    type: block_paths\n    paths: ['.env']\n",
        encoding="utf-8")
    code, _out, _err = handle_hook("pre-tool-use",
                                   {"tool_name": "Edit", "cwd": str(root),
                                    "tool_input": {"file_path": str(root / ".env")}})
    rows = _actions(conn)
    assert code == 2 and len(rows) == 1
    assert (rows[0]["decision"], rows[0]["rule_id"]) == ("block", "secrets")


def test_target_is_truncated_to_detail_chars(root, conn):
    _write_cfg(root, "evidence:\n  detail_chars: 10\n")
    handle_hook("pre-tool-use", {"tool_name": "Bash", "cwd": str(root),
                                 "tool_input": {"command": "echo " + "x" * 500}})
    assert _actions(conn)[0]["target"] == "echo xxxxx"


def test_evidence_can_be_switched_off(root, conn):
    _write_cfg(root, "evidence:\n  enabled: false\n")
    handle_hook("pre-tool-use", {"tool_name": "Bash", "cwd": str(root),
                                 "tool_input": {"command": "git status"}})
    assert _actions(conn) == []


def test_empty_tool_name_probe_is_not_logged(root, conn):
    """Doctor's latency probe sends `{}` to pre-tool-use; logging it polluted
    action_log with `?:75` fake tool calls."""
    handle_hook("pre-tool-use", {"cwd": str(root)})
    assert _actions(conn) == []


def test_circuit_breaker_escalates_on_consecutive_blocks_and_resets_on_allow(root, conn):
    rules.rules_path(root).write_text(
        "rules:\n  - id: secrets\n    type: block_paths\n    paths: ['.env']\n",
        encoding="utf-8")
    blocked_call = {"tool_name": "Edit", "cwd": str(root),
                    "tool_input": {"file_path": str(root / ".env")}}
    assert "[CIRCUIT BREAKER]" not in handle_hook("pre-tool-use", blocked_call)[2]
    assert "[CIRCUIT BREAKER]" not in handle_hook("pre-tool-use", blocked_call)[2]
    code, _out, err3 = handle_hook("pre-tool-use", blocked_call)
    assert code == 2 and "[CIRCUIT BREAKER] Blocked 3 times" in err3

    # an unrelated call in between (this agent's or another session's) must not
    # hide the retry loop
    handle_hook("pre-tool-use", {"tool_name": "Bash", "cwd": str(root),
                                 "tool_input": {"command": "git status"}})
    assert "[CIRCUIT BREAKER] Blocked 4 times" in handle_hook("pre-tool-use", blocked_call)[2]

    # a different target starts its own count
    other = {"tool_name": "Edit", "cwd": str(root),
             "tool_input": {"file_path": str(root / "sub" / ".env")}}
    assert "[CIRCUIT BREAKER]" not in handle_hook("pre-tool-use", other)[2]

    # blocks older than the window no longer count
    conn.execute("UPDATE action_log SET created_at = datetime('now', '-1 hour')")
    conn.commit()
    assert "[CIRCUIT BREAKER]" not in handle_hook("pre-tool-use", blocked_call)[2]


def test_subagent_start_injects_goal_and_conventions_without_moving_watermark(root, conn, cfg):
    from memguard import worklog

    worklog.set_handoff(conn, goal="migrate auth to JWT")
    memory.add_memory(conn, "always use snake_case in python", "convention",
                      cfg=cfg, embed=False)
    memory.add_memory(conn, "pool_size > 1 deadlocks under WAL", "failure",
                      cfg=cfg, embed=False, intent="how to configure pool")
    code, out, err = handle_hook("subagent-start", {"cwd": str(root)})
    assert code == 0 and err == ""
    # Claude Code ignores plain stdout for this event; context must ride in JSON
    hso = json.loads(out)["hookSpecificOutput"]
    assert hso["hookEventName"] == "SubagentStart"
    ctx = hso["additionalContext"]
    assert ctx.startswith("<memguard>Subagent context")
    assert "migrate auth to JWT" in ctx
    assert "snake_case" in ctx and "deadlocks under WAL" in ctx
    # parent session's watermark must stay untouched
    assert worklog.get_watermark(conn, "default") is None


def test_subagent_start_inlines_whole_conventions_that_fit(root, conn, cfg):
    from memguard import worklog

    worklog.set_handoff(conn, goal="word " * 80)
    rule = "bump the version in pyproject.toml and " + "also " * 30 + "in __init__.py"
    essay = "essay " * 400 + "END-OF-ESSAY"
    lesson = "pool_size > 1 deadlocks under WAL " * 10 + "END-OF-LESSON"
    assert len(rule) > hooks_mod._INLINE_MAX_CHARS
    memory.add_memory(conn, rule, "convention", cfg=cfg, embed=False)
    memory.add_memory(conn, essay, "convention", cfg=cfg, embed=False)
    memory.add_memory(conn, lesson, "failure", cfg=cfg, embed=False,
                      intent="how to configure pool")
    ctx = hooks_mod.subagent_index(root, {})
    # a subagent may have no memory_query to follow a pointer with, so the
    # rule itself has to be in the block
    assert rule in ctx
    assert "END-OF-ESSAY" not in ctx and "END-OF-LESSON" not in ctx
    assert ctx.count("-> memory_query(") == 2
    goal_line = next(ln for ln in ctx.splitlines() if ln.startswith("Goal: "))
    assert goal_line.endswith("word...") and len(goal_line) <= 210
    assert hooks_mod.count_tokens(ctx) <= 600 + 10


def test_subagent_start_keeps_failures_when_conventions_fill_the_budget(root, conn, cfg):
    for i in range(8):
        memory.add_memory(conn, f"rule {i}: " + "always do the thing this way " * 12,
                          "convention", cfg=cfg, embed=False)
    memory.add_memory(conn, "pool_size > 1 deadlocks under WAL", "failure",
                      cfg=cfg, embed=False, intent="how to configure pool")
    ctx = hooks_mod.subagent_index(root, {})
    assert "deadlocks under WAL" in ctx
    assert ctx.index("[convention]") < ctx.index("[failure]")
    assert hooks_mod.count_tokens(ctx) <= 600 + 10


def test_broken_trail_never_turns_block_into_allow(root, monkeypatch):
    rules.rules_path(root).write_text(
        "rules:\n  - id: secrets\n    type: block_paths\n    paths: ['.env']\n",
        encoding="utf-8")

    def boom(*_a, **_kw):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(hooks_mod.report, "record_action", boom)
    code, _out, err = handle_hook("pre-tool-use",
                                  {"tool_name": "Edit", "cwd": str(root),
                                   "tool_input": {"file_path": str(root / ".env")}})
    assert code == 2 and "blocked this" in err


# --- path surfacing: the edited file is the query (anchor_recall) ------------

def _anchored(conn, cfg, content, anchor, mtype="decision"):
    return memory.add_memory(conn, content, mtype, cfg=cfg, embed=False,
                             anchor=anchor)[0]


def test_anchor_surfaces_memory_on_edit_of_that_file(root, conn, cfg):
    mid = _anchored(conn, cfg, "mock-fs desynchronizes with overlayfs in CI", "src/db.py")
    (root / "src").mkdir()
    (root / "src" / "db.py").write_text("x = 1", encoding="utf-8")
    code, _out, err = handle_hook("post-tool-use",
                                  {"tool_name": "Edit", "cwd": str(root), "session_id": "s1",
                                   "tool_input": {"file_path": str(root / "src" / "db.py")}})
    # exit 2 is the only PostToolUse channel the model actually reads
    assert code == 2
    assert f"#{mid}" in err and "<memguard-anchor>" in err


def test_anchor_stays_quiet_for_unrelated_file(root, conn, cfg):
    _anchored(conn, cfg, "root cause lived in the pool config", "src/db.py")
    (root / "other.py").write_text("y = 2", encoding="utf-8")
    code, _out, err = handle_hook("post-tool-use",
                                  {"tool_name": "Edit", "cwd": str(root), "session_id": "s1",
                                   "tool_input": {"file_path": str(root / "other.py")}})
    assert code == 0 and err == ""


def test_anchor_fires_once_per_session_however_often_the_file_is_edited(root, conn, cfg):
    _anchored(conn, cfg, "this module may not import doctor at module level", "a.py")
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    payload = {"tool_name": "Write", "cwd": str(root), "session_id": "s7",
               "tool_input": {"path": str(root / "a.py")}}
    first = handle_hook("post-tool-use", dict(payload))
    second = handle_hook("post-tool-use", dict(payload))
    assert first[0] == 2 and second == (0, "", "")


def test_anchor_and_prompt_recall_never_double_inject(root, conn, cfg):
    """Both channels share the recall dedup table on purpose."""
    mid = _anchored(conn, cfg, "the retry loop must not run under the write lock", "a.py")
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    handle_hook("post-tool-use",
                {"tool_name": "Edit", "cwd": str(root), "session_id": "s9",
                 "tool_input": {"file_path": str(root / "a.py")}})
    assert ("project", mid) in memory.recalled(conn, "s9")


def test_glob_and_grep_anchors_both_match(root, conn, cfg):
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("import pytest\n", encoding="utf-8")
    glob_id = _anchored(conn, cfg, "tests are the spec here", "tests/**")
    grep_id = _anchored(conn, cfg, "pytest fixtures leak between modules",
                        "grep:import pytest")
    _write_cfg(root, "anchor_recall:\n  limit: 5\n")
    _code, _out, err = handle_hook("post-tool-use",
                                   {"tool_name": "Edit", "cwd": str(root), "session_id": "s2",
                                    "tool_input": {"file_path": str(root / "tests" / "test_x.py")}})
    assert f"#{glob_id}" in err and f"#{grep_id}" in err


def test_superseded_anchor_is_not_surfaced(root, conn, cfg):
    old = _anchored(conn, cfg, "old claim about this file", "a.py")
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    memory.add_memory(conn, "the current claim", "decision", cfg=cfg, embed=False,
                      anchor="a.py", supersedes=old)
    _code, _out, err = handle_hook("post-tool-use",
                                   {"tool_name": "Edit", "cwd": str(root), "session_id": "s3",
                                    "tool_input": {"file_path": str(root / "a.py")}})
    assert f"#{old}" not in err and "the current claim" in err


def test_anchor_recall_can_be_switched_off(root, conn, cfg):
    _anchored(conn, cfg, "something about this file", "a.py")
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    _write_cfg(root, "anchor_recall:\n  enabled: false\n")
    assert handle_hook("post-tool-use",
                       {"tool_name": "Edit", "cwd": str(root), "session_id": "s4",
                        "tool_input": {"file_path": str(root / "a.py")}}) == (0, "", "")


def test_anchor_block_respects_token_budget(root, conn, cfg, monkeypatch):
    # pinned to the heuristic: with tiktoken installed the same text costs a
    # different number of tokens, and the budget below is cut to the token
    monkeypatch.setattr(hooks_mod, "count_tokens", lambda t: max(1, len(t) // 4) if t else 0)
    _anchored(conn, cfg, "first fact about the module " * 5, "a.py")
    _anchored(conn, cfg, "second fact about the module " * 5, "a.py")
    (root / "a.py").write_text("z = 3", encoding="utf-8")

    def edit(session):
        return handle_hook("post-tool-use",
                           {"tool_name": "Edit", "cwd": str(root), "session_id": session,
                            "tool_input": {"file_path": str(root / "a.py")}})[2]

    full = edit("s5-all").splitlines()
    items = [i for i, ln in enumerate(full) if ln.startswith("- #")]
    assert len(items) == 2
    one_line = sum(hooks_mod.count_tokens(ln) for ln in full[:items[0] + 1])
    _write_cfg(root, f"anchor_recall:\n  budget_tokens: {one_line}\n")  # header + one line
    assert edit("s5-tight").count("- #") == 1


def test_broken_anchor_regex_never_breaks_the_hook(root, conn, cfg):
    _anchored(conn, cfg, "anchored with a bad regex", "grep:[unclosed")
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    assert handle_hook("post-tool-use",
                       {"tool_name": "Edit", "cwd": str(root), "session_id": "s6",
                        "tool_input": {"file_path": str(root / "a.py")}}) == (0, "", "")


# --- deja-vu gate: a failure anchored to the file arrives before the edit ----

def _failure(conn, cfg, content, anchor, intent="how to cache the pool"):
    return memory.add_memory(conn, content, "failure", cfg=cfg, embed=False,
                             anchor=anchor, intent=intent)[0]


def _edit(root, session_id, name="a.py"):
    return {"tool_name": "Edit", "cwd": str(root), "session_id": session_id,
            "tool_input": {"file_path": str(root / name)}}


def test_failure_gate_refuses_first_edit_then_lets_the_retry_through(root, conn, cfg):
    mid = _failure(conn, cfg, "a module-level cache deadlocks under WAL", "a.py")
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    code, _out, err = handle_hook("pre-tool-use", _edit(root, "g1"))
    assert code == 2
    assert f"#{mid}" in err and "<memguard-gate>" in err and "deadlocks under WAL" in err
    assert handle_hook("pre-tool-use", _edit(root, "g1")) == (0, "", "")
    # delivered once already: the post-edit channel must not repeat it
    assert handle_hook("post-tool-use", _edit(root, "g1")) == (0, "", "")


def test_failure_gate_ignores_other_memory_types(root, conn, cfg):
    _anchored(conn, cfg, "context, not a dead end", "a.py")
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    assert handle_hook("pre-tool-use", _edit(root, "g2")) == (0, "", "")


def test_failure_gate_needs_a_session_to_dedup_against(root, conn, cfg):
    _failure(conn, cfg, "a module-level cache deadlocks under WAL", "a.py")
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    payload = _edit(root, "")
    assert handle_hook("pre-tool-use", payload) == (0, "", "")


def test_failure_gate_can_be_switched_off(root, conn, cfg):
    _failure(conn, cfg, "a module-level cache deadlocks under WAL", "a.py")
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    _write_cfg(root, "anchor_recall:\n  pre_edit_failures: false\n")
    assert handle_hook("pre-tool-use", _edit(root, "g3")) == (0, "", "")


def test_failure_gate_falls_back_to_a_pointer_when_the_text_is_too_long(root, conn, cfg):
    mid = _failure(conn, cfg, "the long story of why this broke " * 80, "a.py")
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    code, _out, err = handle_hook("pre-tool-use", _edit(root, "g4"))
    assert code == 2 and f"memory_query({mid})" in err


def test_failure_gate_is_one_shot_however_many_dead_ends_the_file_has(root, conn, cfg):
    ids = [_failure(conn, cfg, f"dead end number {i} " * 30, "a.py") for i in range(4)]
    (root / "a.py").write_text("z = 3", encoding="utf-8")
    code, _out, err = handle_hook("pre-tool-use", _edit(root, "g5"))
    assert code == 2 and all(str(i) in err for i in ids)
    assert handle_hook("pre-tool-use", _edit(root, "g5")) == (0, "", "")


def test_failure_gate_grep_anchor_only_blocks_matching_edit(root, conn, cfg):
    """A grep: failure anchor only hard-blocks in PreToolUse when the edit's own
    text touches the pattern; an unrelated edit in the same file goes through
    and gets the soft PostToolUse pointer instead."""
    mid = _failure(conn, cfg, "bm25 weight does not beat term frequency",
                   "grep:bm25\\(memories_fts")
    (root / "a.py").write_text("def other():\n    return 1\n# bm25(memories_fts)\n",
                               encoding="utf-8")
    unrelated = {"tool_name": "Edit", "cwd": str(root), "session_id": "g-grep",
                 "tool_input": {"file_path": str(root / "a.py"),
                                "old_string": "return 1", "new_string": "return 2"}}
    assert handle_hook("pre-tool-use", unrelated) == (0, "", "")
    # soft post-edit channel still surfaces the pointer once
    p_code, _out, p_err = handle_hook("post-tool-use", unrelated)
    assert p_code == 2 and f"#{mid}" in p_err and "<memguard-anchor>" in p_err

    # in a fresh session, an edit that actually touches the pattern is gated
    matching = {"tool_name": "Edit", "cwd": str(root), "session_id": "g-grep-2",
                "tool_input": {"file_path": str(root / "a.py"),
                               "old_string": "bm25(memories_fts, 1.0)",
                               "new_string": "bm25(memories_fts, 5.0)"}}
    g_code, _out, g_err = handle_hook("pre-tool-use", matching)
    assert g_code == 2 and f"#{mid}" in g_err and "<memguard-gate>" in g_err


def test_failure_gate_block_is_attributed_to_its_own_roi_channel():
    from memguard import roi
    block = "<memguard-gate>held back:\n- #7 [failure] x -> y\n</memguard-gate>"
    assert [roi._CHANNELS[s] for s, _b in roi._BLOCK_RE.findall(block)] == ["gate"]


def test_recall_line_leads_with_the_intent(root, conn, cfg):
    """What lands in the context has to answer 'when does this apply', or a
    failure reads as a bare prohibition."""
    memory.add_memory(conn, "pool_size must stay 1", "failure", cfg=cfg, embed=False,
                      intent="how to run an async pool on SQLite")
    row = dict(conn.execute("SELECT * FROM memories").fetchone())
    row["scope"] = "project"
    assert hooks_mod._recall_line(row, "pointer").startswith(
        "- #1 [failure] how to run an async pool on SQLite -> pool_size")


def test_after_edit_note_reaches_the_model(root, conn, monkeypatch):
    """A formatter that failed on the file just written used to be reported on
    stderr with exit 0 — which lands in the transcript, not in the context."""
    class _P:
        returncode = 1
        stdout = "black: cannot parse x.py"
        stderr = ""

    monkeypatch.setattr(rules.shutil, "which", lambda _x: "fmt")
    monkeypatch.setattr(rules.subprocess, "run", lambda *a, **k: _P())
    rules.rules_path(root).write_text(
        "rules:\n  - id: fmt\n    type: run_after_edit\n    glob: '*.py'\n"
        "    command: 'fmt {file}'\n", encoding="utf-8")
    (root / "x.py").write_text("z = 3", encoding="utf-8")
    code, _out, err = handle_hook("post-tool-use",
                                  {"tool_name": "Write", "cwd": str(root),
                                   "tool_input": {"file_path": str(root / "x.py")}})
    assert code == 2 and "cannot parse" in err
