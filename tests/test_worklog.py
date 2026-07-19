"""WP2: handoff (single overwritable object) + open questions (persist until
closed) + their session-start injection, CLI and MCP surfaces."""

from __future__ import annotations

from click.testing import CliRunner

from memguard import db, mcp, worklog
from memguard.cli import cli
from memguard.hooks import handle_hook


def _invoke(args, input=None):
    return CliRunner().invoke(cli, args, input=input, catch_exceptions=False)


# --- handoff core ---------------------------------------------------------- #

def test_handoff_upsert_merges_omitted_fields(conn):
    worklog.set_handoff(conn, goal="ship WP2", progress="schema done")
    worklog.set_handoff(conn, next_step="write tests")  # goal/progress omitted
    row = worklog.get_handoff(conn)
    assert row["goal"] == "ship WP2"           # kept
    assert row["progress"] == "schema done"    # kept
    assert row["next_step"] == "write tests"   # updated


def test_handoff_is_single_object(conn):
    worklog.set_handoff(conn, goal="a")
    worklog.set_handoff(conn, goal="b")
    assert conn.execute("SELECT COUNT(*) AS n FROM handoff").fetchone()["n"] == 1
    assert worklog.get_handoff(conn)["goal"] == "b"


def test_clear_handoff(conn):
    worklog.set_handoff(conn, goal="x")
    assert worklog.clear_handoff(conn) is True
    assert worklog.get_handoff(conn) is None
    assert worklog.clear_handoff(conn) is False


# --- open questions core --------------------------------------------------- #

def test_questions_persist_until_closed(conn):
    q1 = worklog.add_question(conn, "vector or FTS default?")
    worklog.add_question(conn, "monorepo project keys?")
    assert len(worklog.list_questions(conn)) == 2

    assert worklog.close_question(conn, q1) is True
    open_now = worklog.list_questions(conn)
    assert len(open_now) == 1 and open_now[0]["question"].startswith("monorepo")
    # closing again / a missing id is a no-op, not an error
    assert worklog.close_question(conn, q1) is False
    assert len(worklog.list_questions(conn, status=None)) == 2  # closed row still there


def test_empty_question_rejected(conn):
    try:
        worklog.add_question(conn, "   ")
    except ValueError:
        return
    raise AssertionError("empty question should raise")


# --- session-start rendering ---------------------------------------------- #

def test_render_block_empty_when_nothing(conn):
    assert worklog.render_block(conn) == ""


def test_render_block_has_handoff_and_questions(conn):
    worklog.set_handoff(conn, goal="ship WP2", next_step="tests")
    worklog.add_question(conn, "default project key?")
    block = worklog.render_block(conn)
    assert block.startswith("<memguard-worklog>") and block.endswith("</memguard-worklog>")
    assert "ship WP2" in block and "Next: tests" in block
    assert "do NOT silently drop" in block and "default project key?" in block


def test_render_block_respects_budget(conn):
    worklog.set_handoff(conn, goal="g" * 200)
    for i in range(50):
        worklog.add_question(conn, f"question number {i} " + "x" * 50)
    block = worklog.render_block(conn, budget=40)
    from memguard.tokens import count_tokens
    assert count_tokens(block) <= 40 + 10  # closing tag may nudge slightly over


# --- session-start hook wires the block in --------------------------------- #

def test_session_start_hook_injects_worklog(root):
    _invoke(["init", str(root)])
    worklog.set_handoff(db.connect(), next_step="do the thing")
    code, out, _err = handle_hook("session-start", {"cwd": str(root)})
    assert code == 0 and "<memguard-worklog>" in out and "do the thing" in out


# --- CLI ------------------------------------------------------------------- #

def test_cli_handoff_set_show_clear(root):
    assert "(no handoff set)" in _invoke(["handoff"]).output
    _invoke(["handoff", "--goal", "ship WP2", "--next", "write tests"])
    shown = _invoke(["handoff"]).output
    assert "ship WP2" in shown and "write tests" in shown
    assert "cleared" in _invoke(["handoff", "--clear"]).output
    assert "(no handoff set)" in _invoke(["handoff"]).output


def test_cli_questions_add_list_close(root):
    assert "(no open questions)" in _invoke(["questions"]).output
    out = _invoke(["questions", "add", "which default mode?"]).output
    assert "opened question #1" in out
    assert "which default mode?" in _invoke(["questions"]).output
    assert "closed #1" in _invoke(["questions", "close", "1"]).output
    assert "(no open questions)" in _invoke(["questions"]).output
    assert "no open question #1" in _invoke(["questions", "close", "1"]).output


# --- MCP ------------------------------------------------------------------- #

def _call(conn, name, args):
    return mcp._dispatch_tool(name, args, conn, cfg={})


def test_mcp_handoff_roundtrip(conn):
    assert "No handoff set" in _call(conn, "handoff_get", {})["content"][0]["text"]
    _call(conn, "handoff_set", {"goal": "ship WP2", "next_step": "ship it"})
    txt = _call(conn, "handoff_get", {})["content"][0]["text"]
    assert "ship WP2" in txt and "Next: ship it" in txt
    # merged `handoff` tool: no arguments means read, not an error
    empty = _call(conn, "handoff_set", {})
    assert empty["isError"] is False and "ship WP2" in empty["content"][0]["text"]


def test_mcp_questions_roundtrip(conn):
    add = _call(conn, "question_add", {"question": "keep or drop?"})
    assert "#1" in add["content"][0]["text"]
    assert "keep or drop?" in _call(conn, "questions_list", {})["content"][0]["text"]
    closed = _call(conn, "question_close", {"id": 1})
    assert closed["isError"] is False and "Closed" in closed["content"][0]["text"]
    assert "No open questions" in _call(conn, "questions_list", {})["content"][0]["text"]
    assert _call(conn, "question_close", {"id": 1})["isError"] is True
