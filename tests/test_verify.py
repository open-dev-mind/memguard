"""WP4: Stop-hook claim verification. Feeds synthetic transcripts (the Claude
Code JSONL shape) through verify_claims and the hook dispatcher."""

from __future__ import annotations

import json

from memguard import report, verify
from memguard.hooks import handle_hook

_ON = {"verify": {"enabled": True}}
_OFF = {"verify": {"enabled": False}}


def _user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def _assistant(text, *tool_names):
    content = [{"type": "text", "text": text}]
    for n in tool_names:
        content.append({"type": "tool_use", "name": n, "input": {}})
    return {"type": "assistant", "message": {"role": "assistant", "content": content}}


def _bash(text, command):
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "text", "text": text},
        {"type": "tool_use", "name": "Bash", "input": {"command": command}}]}}


def _tool_result():
    return {"type": "user", "message": {"role": "user",
            "content": [{"type": "tool_result", "content": "ok"}]}}


def _transcript(tmp_path, *entries):
    p = tmp_path / "transcript.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
    return {"transcript_path": str(p)}


# --- opt-in gating --------------------------------------------------------- #

def test_disabled_by_default(tmp_path):
    payload = _transcript(tmp_path, _user("go"), _assistant("Saved it to memory."))
    assert verify.verify_claims(payload, _OFF) is None


def test_stop_hook_active_never_loops(tmp_path):
    payload = _transcript(tmp_path, _user("go"), _assistant("Saved it to memory."))
    payload["stop_hook_active"] = True
    assert verify.verify_claims(payload, _ON) is None


# --- mismatch detection ---------------------------------------------------- #

def test_claim_without_tool_is_flagged(tmp_path):
    payload = _transcript(tmp_path, _user("go"),
                          _assistant("Done. I saved that decision to memory."))
    note = verify.verify_claims(payload, _ON)
    assert note and "a memory" in note


def test_claim_backed_by_mcp_tool_passes(tmp_path):
    payload = _transcript(tmp_path, _user("go"),
                          _assistant("Saved it to memory.", "mcp__memguard__memory_add"))
    assert verify.verify_claims(payload, _ON) is None


def test_claim_backed_by_bash_passes(tmp_path):
    payload = _transcript(tmp_path, _user("go"),
                          _bash("Handoff updated.", "python -m memguard handoff --next x"))
    assert verify.verify_claims(payload, _ON) is None


def test_only_current_turn_counts(tmp_path):
    """A memory_add in a previous turn does not excuse a fresh unbacked claim."""
    payload = _transcript(
        tmp_path,
        _user("first"), _assistant("saving", "mcp__memguard__memory_add"),
        _tool_result(), _assistant("saved to memory in that turn"),
        _user("second"), _assistant("I saved this new note to memory."))
    note = verify.verify_claims(payload, _ON)
    assert note and "a memory" in note


def test_polish_claim_detected(tmp_path):
    payload = _transcript(tmp_path, _user("zrób"),
                          _assistant("Gotowe, zapisałem decyzję do pamięci."))
    assert verify.verify_claims(payload, _ON) is not None


def test_no_claim_no_warning(tmp_path):
    payload = _transcript(tmp_path, _user("go"),
                          _assistant("I refactored the parser and ran the tests."))
    assert verify.verify_claims(payload, _ON) is None


def test_filename_mention_is_not_a_claim(tmp_path):
    """Editing memory.py is not saving a memory — must not trip the check."""
    payload = _transcript(tmp_path, _user("go"),
                          _assistant("Done. I added a helper in memory.py and ran tests."))
    assert verify.verify_claims(payload, _ON) is None


# --- hook integration ------------------------------------------------------ #

def test_stop_hook_blocks_on_mismatch(root, tmp_path):
    (root / ".memguard" / "config.yaml").write_text(
        "verify:\n  enabled: true\n", encoding="utf-8")
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps(_user("go")) + "\n"
                 + json.dumps(_assistant("Saved it to memory.")), encoding="utf-8")
    code, _out, err = handle_hook("stop", {"cwd": str(root), "transcript_path": str(p)})
    assert code == 2 and "a memory" in err


def test_stop_hook_allows_when_disabled(root, tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps(_user("go")) + "\n"
                 + json.dumps(_assistant("Saved it to memory.")), encoding="utf-8")
    code, _out, _err = handle_hook("stop", {"cwd": str(root), "transcript_path": str(p)})
    assert code == 0


# --- mentioned, not claimed ------------------------------------------------ #

def test_quoted_hypothetical_claim_is_not_a_claim(tmp_path):
    """The check's first firing ever: a reply explaining the mechanism, quoting
    the very sentence it catches. Talking about the trap is not falling in it."""
    payload = _transcript(tmp_path, _user("go"), _assistant(
        'Od teraz hook działa też na mnie: jeśli kiedyś napiszę '
        '„zapisałem to do pamięci" bez wywołania, tura zostanie zablokowana.'))
    assert verify.verify_claims(payload, _ON) is None


def test_backticked_tool_name_is_not_a_claim(tmp_path):
    payload = _transcript(tmp_path, _user("go"), _assistant(
        "The stop branch now calls `memory_add` nowhere; it only reads the transcript."))
    assert verify.verify_claims(payload, _ON) is None


def test_quoted_object_still_leaves_a_real_claim(tmp_path):
    """Guard against over-stripping: the verb and 'memory' sit outside the
    quotes, so blanking the quoted object must not hide the claim."""
    payload = _transcript(tmp_path, _user("go"),
                          _assistant('I saved the note about "the parser" to memory.'))
    note = verify.verify_claims(payload, _ON)
    assert note and "a memory" in note


def test_stray_quote_does_not_swallow_the_reply(tmp_path):
    """One unclosed quote must blank nothing — otherwise a single " would be a
    blanket exemption for everything after it."""
    payload = _transcript(tmp_path, _user("go"), _assistant(
        'The flag is called "verify.enabled and I saved that decision to memory.'))
    note = verify.verify_claims(payload, _ON)
    assert note and "a memory" in note


# --- firing log ------------------------------------------------------------ #

def _fires(conn):
    return {r["rule_id"]: r["n"] for r in conn.execute(
        "SELECT rule_id, COUNT(*) AS n FROM rule_events WHERE kind = ? GROUP BY rule_id",
        (verify.RULE_KIND,))}


def _enable(root):
    (root / ".memguard" / "config.yaml").write_text(
        "verify:\n  enabled: true\n", encoding="utf-8")


def test_firing_is_logged_per_category(conn, root, tmp_path):
    _enable(root)
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps(_user("go")) + "\n" + json.dumps(
        _assistant("Saved it to memory and updated the handoff.")), encoding="utf-8")
    code, _out, _err = handle_hook("stop", {"cwd": str(root), "transcript_path": str(p)})
    assert code == 2
    assert _fires(conn) == {"verify:memory": 1, "verify:handoff": 1}


def test_backed_claim_logs_nothing(conn, root, tmp_path):
    _enable(root)
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps(_user("go")) + "\n" + json.dumps(
        _assistant("Saved it to memory.", "mcp__memguard__memory_add")), encoding="utf-8")
    code, _out, _err = handle_hook("stop", {"cwd": str(root), "transcript_path": str(p)})
    assert code == 0 and _fires(conn) == {}


def test_report_separates_off_from_never_fired(conn, root, tmp_path):
    """The blind spot this log exists to close: a zero means nothing unless the
    report also says whether the check was armed."""
    assert "Claim checks: off - unmeasured" in report.build_report(conn, root)
    _enable(root)
    assert "no unbacked claim caught yet" in report.build_report(conn, root)


def test_report_counts_firings_and_keeps_them_out_of_rules(conn, root, tmp_path):
    _enable(root)
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps(_user("go")) + "\n"
                 + json.dumps(_assistant("Saved it to memory.")), encoding="utf-8")
    handle_hook("stop", {"cwd": str(root), "transcript_path": str(p)})
    rep = report.build_report(conn, root)
    assert "Claim checks: on - 1 unbacked claim(s) since" in rep
    assert "verify:memory:1" in rep
    assert "(removed rule)" not in rep  # not a rules.yaml rule, must not read as one


def test_no_transcript_path_is_quiet():
    """Kimi payloads carry no transcript_path — verify must no-op, not crash."""
    assert verify.verify_claims({}, _ON) is None
    assert verify.verify_claims({"stop_hook_active": False}, _ON) is None


# --- negation ---------------------------------------------------------------- #

def test_negated_sentence_is_not_a_claim(tmp_path):
    """Real false positive (2026-10-25, #133): a sentence saying something did
    NOT reach memory matched `do pamięci` and blocked the turn."""
    payload = _transcript(tmp_path, _user("go"), _assistant(
        "Nic z niej nie trafiło do pamięci MemGuarda: Gemini nie zapisało żadnego wpisu."))
    assert verify.verify_claims(payload, _ON) is None


def test_english_negation_is_not_a_claim(tmp_path):
    payload = _transcript(tmp_path, _user("go"), _assistant(
        "I haven't saved anything to memory yet, and the handoff was not updated."))
    assert verify.verify_claims(payload, _ON) is None


def test_negation_inside_the_matched_span_is_not_a_claim(tmp_path):
    payload = _transcript(tmp_path, _user("go"),
                          _assistant("I saved nothing to memory this turn."))
    assert verify.verify_claims(payload, _ON) is None


def test_negation_in_another_clause_keeps_the_claim(tmp_path):
    """Negation only covers its own clause: a real claim next to an unrelated
    'nie' must still be caught, or every reply with a 'not' is exempt."""
    payload = _transcript(tmp_path, _user("go"), _assistant(
        "Zapisałem decyzję do pamięci, ale nie zmieniłem kodu."))
    note = verify.verify_claims(payload, _ON)
    assert note and "a memory" in note


def test_negation_in_an_earlier_sentence_keeps_the_claim(tmp_path):
    payload = _transcript(tmp_path, _user("go"), _assistant(
        "Nie ruszałem testów. Zapisałem to do pamięci."))
    note = verify.verify_claims(payload, _ON)
    assert note and "a memory" in note


def test_negation_word_inside_another_word_does_not_count(tmp_path):
    payload = _transcript(tmp_path, _user("go"), _assistant(
        "Niezależnie od wyniku zapisałem to do pamięci."))
    note = verify.verify_claims(payload, _ON)
    assert note and "a memory" in note
