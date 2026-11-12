"""Team memory through git: export / import of .memguard/shared.jsonl."""

from __future__ import annotations

import json

from click.testing import CliRunner

from memguard import db, memory, share
from memguard.cli import cli
from memguard.hooks import handle_hook


def _add(conn, cfg, content, mtype="decision", **kw):
    return memory.add_memory(conn, content, mtype, cfg=cfg, embed=False, **kw)[0]


def _other_store(tmp_path, name="teammate"):
    other = tmp_path / name
    (other / db.DIR_NAME).mkdir(parents=True)
    return other, db.connect(other / db.DIR_NAME / db.DB_NAME)


def _active(conn):
    return {r["content"] for r in
            conn.execute(f"SELECT content FROM memories WHERE {memory._ACTIVE}")}


def test_export_then_import_carries_memory_to_another_store(root, conn, cfg, tmp_path):
    _add(conn, cfg, "auth goes through JWT", tags="auth,api", anchor="src/auth.py")
    _add(conn, cfg, "pool_size must stay 1", "failure", intent="how to pool on SQLite")
    assert share.export_file(conn, root) == (2, True)
    assert "merge=union" in (root / ".gitattributes").read_text(encoding="utf-8")

    other, oconn = _other_store(tmp_path)
    share.shared_path(other).write_bytes(share.shared_path(root).read_bytes())
    assert share.import_file(oconn, other) == (2, 0)
    row = oconn.execute("SELECT * FROM memories WHERE type = 'failure'").fetchone()
    assert row["intent"] == "how to pool on SQLite"
    assert json.loads(oconn.execute(
        "SELECT tags FROM memories WHERE anchor = 'src/auth.py'").fetchone()["tags"]) == \
        ["auth", "api"]
    # the imported text is searchable straight away
    assert memory.search(oconn, "JWT", mode="fts", cfg=cfg)
    oconn.close()


def test_the_same_memories_export_to_the_same_bytes_on_every_machine(root, conn, cfg, tmp_path):
    _add(conn, cfg, "first fact")
    _add(conn, cfg, "second fact")
    share.export_file(conn, root)
    other, oconn = _other_store(tmp_path)
    share.shared_path(other).write_bytes(share.shared_path(root).read_bytes())
    share.export_file(oconn, other)
    assert share.shared_path(other).read_bytes() == share.shared_path(root).read_bytes()
    oconn.close()


def test_import_is_idempotent(root, conn, cfg):
    _add(conn, cfg, "a fact")
    share.export_file(conn, root)
    assert share.import_file(conn, root) == (0, 0)
    assert share.import_file(conn, root, only_if_changed=True) is None


def test_superseding_crosses_machines_by_key(root, conn, cfg, tmp_path):
    old = _add(conn, cfg, "deploy with docker compose")
    share.export_file(conn, root)
    other, oconn = _other_store(tmp_path)
    share.shared_path(other).write_bytes(share.shared_path(root).read_bytes())
    share.import_file(oconn, other)

    _add(conn, cfg, "deploy with kubernetes", supersedes=old)
    share.export_file(conn, root)
    share.shared_path(other).write_bytes(share.shared_path(root).read_bytes())
    assert share.import_file(oconn, other) == (1, 1)
    assert _active(oconn) == {"deploy with kubernetes"}
    oconn.close()


def test_a_stale_export_does_not_revive_a_retired_memory(root, conn, cfg):
    old = _add(conn, cfg, "deploy with docker compose")
    share.export_file(conn, root)
    stale = share.shared_path(root).read_text(encoding="utf-8")
    _add(conn, cfg, "deploy with kubernetes", supersedes=old)
    assert share.import_text(conn, stale) == (0, 0)
    assert _active(conn) == {"deploy with kubernetes"}


def test_history_travels_so_a_third_machine_reexports_the_same_bytes(root, conn, cfg, tmp_path):
    old = _add(conn, cfg, "deploy with docker compose")
    mid = _add(conn, cfg, "deploy with kubernetes", supersedes=old)
    _add(conn, cfg, "deploy with nomad", supersedes=mid)
    share.export_file(conn, root)
    other, oconn = _other_store(tmp_path)
    share.shared_path(other).write_bytes(share.shared_path(root).read_bytes())
    assert share.import_file(oconn, other) == (3, 0)
    assert _active(oconn) == {"deploy with nomad"}
    share.export_file(oconn, other)
    assert share.shared_path(other).read_bytes() == share.shared_path(root).read_bytes()
    oconn.close()


def test_a_supersedes_cycle_in_the_file_cannot_hang_the_import(conn):
    a = {"type": "decision", "content": "a", "supersedes": share._key("decision", None, "b")}
    b = {"type": "decision", "content": "b", "supersedes": share._key("decision", None, "a")}
    assert share.import_text(conn, json.dumps(a) + "\n" + json.dumps(b))[0] == 2


def test_export_keeps_teammates_lines_it_had_not_imported_yet(root, conn, cfg, tmp_path):
    other, oconn = _other_store(tmp_path)
    _add(oconn, cfg, "a teammate's fact")
    share.export_file(oconn, other)
    oconn.close()
    share.shared_path(root).write_bytes(share.shared_path(other).read_bytes())
    _add(conn, cfg, "my own fact")
    assert share.export_file(conn, root)[0] == 2
    assert "a teammate's fact" in share.shared_path(root).read_text(encoding="utf-8")


def test_union_merged_file_with_duplicates_and_junk_still_imports(conn):
    line = json.dumps({"type": "decision", "content": "kept once"})
    text = "\n".join([line, line, "<<<<<<< HEAD", "not json", '{"type": "nope", "content": "x"}',
                      '{"type": "decision", "content": "  "}'])
    assert share.import_text(conn, text) == (1, 0)


def test_export_redacts_secrets_stored_before_redaction_existed(root, conn, cfg):
    key = "sk-" + "a1B2c3D4" * 4
    cfg["hygiene"]["redact_secrets"] = False
    _add(conn, cfg, f"staging key {key}")
    share.export_file(conn, root)
    text = share.shared_path(root).read_text(encoding="utf-8")
    assert key not in text and "[REDACTED:api-key]" in text


def test_session_start_imports_a_changed_shared_file_once(root, conn, cfg, tmp_path):
    other, oconn = _other_store(tmp_path)
    _add(oconn, cfg, "pulled from the team")
    share.export_file(oconn, other)
    oconn.close()
    share.shared_path(root).write_bytes(share.shared_path(other).read_bytes())
    payload = {"cwd": str(root), "session_id": "s1"}
    handle_hook("session-start", dict(payload))
    assert _active(conn) == {"pulled from the team"}
    conn.execute("DELETE FROM memories")
    conn.commit()
    handle_hook("session-start", dict(payload))  # same file: nothing to do
    assert _active(conn) == set()


def test_cli_export_and_import(root, conn, cfg):
    _add(conn, cfg, "a fact for the team")
    r = CliRunner().invoke(cli, ["export"])
    assert r.exit_code == 0 and "exported 1" in r.output
    r = CliRunner().invoke(cli, ["import"])
    assert r.exit_code == 0 and "imported 0" in r.output
    share.shared_path(root).unlink()
    assert CliRunner().invoke(cli, ["import"]).exit_code != 0


def test_import_redacts_secrets_and_does_not_duplicate_on_reimport(conn):
    line = json.dumps({"type": "decision",
                       "content": "use key nvapi-abc123def456ghi789jkl012mno345 for NIM"})
    assert share.import_text(conn, line) == (1, 0)
    # the stored row is keyed over its redacted text; the file's raw text has
    # to land on the same key or every import adds the line again
    assert share.import_text(conn, line) == (0, 0)
    stored = [r["content"] for r in conn.execute("SELECT content FROM memories")]
    assert stored == ["use key [REDACTED:api-key] for NIM"]


def test_import_survives_fields_of_the_wrong_type(conn):
    lines = [{"type": "decision", "content": "a", "intent": 5},
             {"type": "decision", "content": "b", "anchor": ["src"]},
             {"type": "decision", "content": "c", "tainted": {"x": 1}, "tags": "auth"},
             {"type": "decision", "content": "d", "created_at": 20260101, "source_tool": 3},
             {"type": "decision", "content": "good one", "anchor": "src/a.py"}]
    assert share.import_text(conn, "\n".join(json.dumps(e) for e in lines)) == (5, 0)
    row = conn.execute("SELECT anchor, intent FROM memories WHERE content = 'b'").fetchone()
    assert row["anchor"] is None and row["intent"] is None
