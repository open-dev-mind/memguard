"""Write-path hygiene: secret redaction and the external-content label."""

from __future__ import annotations

import json

import pytest

from memguard import bootstrap, doctor, hygiene, memory
from memguard.hooks import handle_hook

_FAKE_KEY = "sk-" + "a1B2c3D4" * 4


@pytest.mark.parametrize("text, kind", [
    (f"the key is {_FAKE_KEY} for now", "api-key"),
    ("header was Authorization: Bearer abcdefghij0123456789xyz", "bearer"),
    ("set password = hunter2Zx9Lq77 in the vault", "credential"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----", "private-key"),
])
def test_redact_replaces_the_secret_and_names_its_kind(text, kind):
    out, kinds = hygiene.redact(text)
    assert kinds == [kind] and f"[REDACTED:{kind}]" in out
    assert "hunter2Zx9Lq77" not in out and _FAKE_KEY not in out and "MIIE" not in out


@pytest.mark.parametrize("text", [
    "password: see the vault, never the repo",
    "the token budget is 300 and the secret is patience",
    "auth goes through JWT, not sessions",
    "api_key = NVIDIA_API_KEY",
])
def test_redact_leaves_prose_about_credentials_alone(text):
    assert hygiene.redact(text) == (text, [])


def test_redact_keeps_the_words_around_a_named_credential():
    out, _kinds = hygiene.redact("api_key = abc123def456ghi789 # rotate monthly")
    assert out == "api_key = [REDACTED:credential] # rotate monthly"


def test_add_memory_stores_the_redacted_text_and_says_so(conn, cfg):
    warns = []
    mid, _ = memory.add_memory(conn, f"staging uses {_FAKE_KEY}", "decision", cfg=cfg,
                               embed=False, warn=warns.append)
    stored = memory.get_memory(conn, mid)["content"]
    assert _FAKE_KEY not in stored and "[REDACTED:api-key]" in stored
    assert any("redacted" in w for w in warns)


def test_redaction_can_be_switched_off(conn, cfg):
    cfg["hygiene"]["redact_secrets"] = False
    mid, _ = memory.add_memory(conn, f"fixture value {_FAKE_KEY}", "decision", cfg=cfg,
                               embed=False)
    assert _FAKE_KEY in memory.get_memory(conn, mid)["content"]


def _post(root, tool, session_id, **extra):
    return handle_hook("post-tool-use",
                       {"tool_name": tool, "cwd": str(root), "session_id": session_id, **extra})


def _saved(mid):
    return {"tool_response": [{"type": "text", "text": f"Saved memory #{mid}."}]}


def test_memory_saved_after_an_external_read_is_labelled(root, conn, cfg):
    mid, _ = memory.add_memory(conn, "the vendor docs say to pin v2", "decision", cfg=cfg,
                               embed=False)
    assert _post(root, "WebFetch", "t1") == (0, "", "")
    _post(root, "mcp__memguard__memory_add", "t1", **_saved(mid))
    row = memory.get_memory(conn, mid)
    assert row["tainted"] == "WebFetch" and row["session"] == "t1"
    assert memory.display(row).startswith("[unverified, saved after WebFetch] ")


def test_memory_saved_in_a_clean_session_gets_provenance_but_no_label(root, conn, cfg):
    mid, _ = memory.add_memory(conn, "we chose WAL mode", "decision", cfg=cfg, embed=False)
    _post(root, "WebFetch", "other-session")
    _post(root, "mcp__memguard__memory_add", "t2", **_saved(mid))
    row = memory.get_memory(conn, mid)
    assert row["tainted"] is None and row["session"] == "t2"


def test_foreign_mcp_tools_taint_but_memguards_own_do_not(root, conn, cfg):
    mid, _ = memory.add_memory(conn, "a fact", "decision", cfg=cfg, embed=False)
    _post(root, "mcp__memguard__memory_query", "t3")
    _post(root, "mcp__memguard__memory_add", "t3", **_saved(mid))
    assert memory.get_memory(conn, mid)["tainted"] is None
    _post(root, "mcp__browser__get_page_text", "t3")
    _post(root, "mcp__memguard__memory_add", "t3", **_saved(mid))
    assert memory.get_memory(conn, mid)["tainted"] == "mcp__browser__get_page_text"


def test_trust_clears_the_label(root, conn, cfg):
    mid, _ = memory.add_memory(conn, "a fact worth keeping", "decision", cfg=cfg, embed=False)
    _post(root, "WebSearch", "t4")
    _post(root, "mcp__memguard__memory_add", "t4", **_saved(mid))
    assert memory.annotate(conn, mid, trust=True)["tainted"] is None


def test_taint_tracking_can_be_switched_off(root, conn, cfg):
    (root / ".memguard" / "config.yaml").write_text("hygiene:\n  taint: false\n",
                                                    encoding="utf-8")
    mid, _ = memory.add_memory(conn, "a fact", "decision", cfg=cfg, embed=False)
    _post(root, "WebFetch", "t5")
    _post(root, "mcp__memguard__memory_add", "t5", **_saved(mid))
    assert memory.get_memory(conn, mid)["tainted"] is None


def test_init_moves_an_older_release_matcher_and_doctor_flags_it(root):
    settings = root / ".claude" / "settings.json"
    settings.parent.mkdir()
    old = {"hooks": {"PostToolUse": [{"matcher": "Edit|Write|MultiEdit|NotebookEdit", "hooks": [
        {"type": "command", "command": "python -m memguard hook post-tool-use"}]}]}}
    settings.write_text(json.dumps(old), encoding="utf-8")
    assert bootstrap.stale_claude_matchers(old) == ["PostToolUse"]
    # the hooks still run, so this must not read as "hooks not working"
    assert doctor._check_hooks(root).status == doctor.FAIL  # other events missing
    assert doctor._check_hook_matchers(root).status == doctor.WARN
    bootstrap._merge_claude_settings(root, lambda _m: None)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["hooks"]["PostToolUse"][0]["matcher"] == \
        bootstrap.HOOK_DEFS["PostToolUse"]["matcher"]
    assert len(data["hooks"]["PostToolUse"]) == 1
    assert doctor._check_hooks(root).status == doctor.OK
    assert doctor._check_hook_matchers(root).status == doctor.OK


def test_a_catch_all_matcher_is_not_stale():
    data = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
        {"type": "command", "command": "python -m memguard hook pre-tool-use"}]}]}}
    assert bootstrap.stale_claude_matchers(data) == []
