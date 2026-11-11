"""Recall ROI loop (WP6 stage 2): does an injected memory actually get used?

Every memory system injects blindly; none checks what happened next. Claude
Code keeps full session transcripts locally (`~/.claude/projects/<munged>/
*.jsonl`), and hook injections land there as `attachment` entries — so a
model-free offline pass can attribute each `<memguard-recall>` injection to
its memory id and look for consumption signals later in the same session:

  used = 2 — the agent fetched that id (memory_query/memory_get pointer);
  used = 1 — assistant text overlaps the memory's distinctive tokens;
  used = 0 — injected, never consumed (the tokens were wasted).

Results are upserted per session into `recall_roi`; `roi_scans` keys files by
size so unchanged transcripts are skipped and grown ones rescanned. Aggregates
feed two consumers: `memguard roi` / `memguard report` (visibility) and the
recall hook (a score penalty for repeatedly-unused memories — the feedback
that makes automatic recall self-tuning).

Claude Code transcripts only for now; other CLIs keep their own formats.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Callable, Optional

from memguard.tokens import count_tokens

# The session-start index has no suffix at all (`<memguard>`), so the optional
# group must be able to match empty — and the closing tag is a backreference,
# which keeps `<memguard>...</memguard-recall>` from ever pairing up.
_BLOCK_RE = re.compile(r"<memguard(-recall|-anchor|-gate|)>(.*?)</memguard\1>", re.S)
_ITEM_RE = re.compile(r"^- (\[user\] )?#(\d+) ")
# tag suffix -> channel name stored in recall_roi
_CHANNELS = {"-recall": "recall", "-anchor": "anchor", "-gate": "gate", "": "session"}

# Words too generic to prove the assistant used *this* memory.
_STOPWORDS = {"memguard", "memory", "project", "session", "should", "always"}
_MIN_TOKEN_LEN = 6
_TOKEN_CAP = 12
_OVERLAP_NEED = 3

Resolver = Callable[[str, int], Optional[str]]


def claude_projects_dir() -> Path:
    """Where Claude Code keeps transcripts; CLAUDE_CONFIG_DIR overrides ~/.claude."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home() / ".claude") / "projects"


def transcript_dir(root: Path) -> Path:
    """Claude Code munges the project path into a directory name: every
    non-alphanumeric character becomes '-' (C:\\Users\\x -> C--Users-x)."""
    munged = re.sub(r"[^A-Za-z0-9-]", "-", str(root))
    return claude_projects_dir() / munged


# --------------------------------------------------------------------------- #
# parsing one transcript
# --------------------------------------------------------------------------- #

def _informative_tokens(content: str) -> list[str]:
    """Up to _TOKEN_CAP distinctive lowercase tokens of a memory's content."""
    out: list[str] = []
    for w in re.findall(rf"[a-zA-Z_][a-zA-Z0-9_.]{{{_MIN_TOKEN_LEN - 1},}}", content.lower()):
        if w in _STOPWORDS or w in out:
            continue
        out.append(w)
        if len(out) >= _TOKEN_CAP:
            break
    return out


def _overlaps(content: str, blob: str) -> bool:
    toks = _informative_tokens(content)
    if not toks:
        return False
    hits = sum(1 for t in toks if t in blob)
    return hits >= min(_OVERLAP_NEED, len(toks))


def _injection_texts(entry: dict) -> list[str]:
    """Every place an injected memguard block can sit in a transcript entry.

    Injections are `attachment` entries, and only those. Hook output carrying
    `content` covers SessionStart and UserPromptSubmit; the PostToolUse anchor
    block is an attachment too, but a different one: exit 2 makes it a
    `hook_blocking_error`, whose text sits in `blockingError` (a dict wrapping
    a string of the same name, or the bare string) and never in `content`.
    Reading `content` alone made the whole anchor channel invisible to ROI.

    Nothing on a user-role entry is read. Its plain text is the user's own
    prompt, and a prompt quoting a block is not an injection; its tool results
    are output the agent asked for, and a command that prints a memguard block
    is an echo of one, not a delivery of one. That path used to be read on the
    assumption that the anchor block landed there — across this repo's 18
    transcripts it never delivered a real injection, only 8 echoes (a printed
    diagnostic, a replayed recall block), each of which inflated the cost side
    of a memory that was never actually injected.
    """
    if entry.get("type") != "attachment":
        return []
    att = entry.get("attachment") or {}
    err = att.get("blockingError")
    if isinstance(err, dict):
        err = err.get("blockingError")
    return [str(att.get("content") or ""), str(err or "")]


def _tool_results(entry: dict) -> list[dict]:
    content = (entry.get("message") or {}).get("content")
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return ""


def _gate_text(block: dict) -> str:
    """The deja-vu gate's block, when *block* is the refusal that carried it.

    A PreToolUse refusal is the one injection that does not arrive as an
    attachment: the client hands it to the model as the refused tool's own
    error result. Tool results are otherwise never read (see above — a command
    that prints a block is an echo), so this goes by origin, not by content:
    an error result the client itself prefixed as a PreToolUse hook error from
    our hook command. A Bash call that merely printed a gate block has neither.
    """
    if not block.get("is_error"):
        return ""
    text = _result_text(block)
    if not text.startswith("PreToolUse:") or "memguard hook pre-tool-use" not in text:
        return ""
    return text


def _entries(lines: list[str]):
    for raw in lines:
        try:
            entry = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(entry, dict):
            yield entry


def parse_transcript(lines: list[str], resolve_content: Resolver) -> dict:
    """(scope, memory_id) -> {injected, used, tokens, by_channel} for one session.

    Injections come from every hook block a transcript carries: `<memguard-recall>`
    (prompt recall), `<memguard-anchor>` (post-edit), `<memguard-gate>` (the
    pre-edit refusal, see `_gate_text`) and the bare `<memguard>`
    session-start index — only lines carrying `#id` are attributable, so
    pre-0.3.0 blocks and session-start blocks written before ids were added
    are skipped. All are costed the same way, but `by_channel` keeps them
    apart, because "this channel fires and what it delivers gets read" is
    otherwise unanswerable from the totals — the question that exposed the
    anchor channel being parsed out entirely.
    Usage signals come from `assistant` entries.
    Order inside the session is deliberately ignored: one flat pass, and a
    memory_get anywhere in the session counts for an injection anywhere.
    """
    inj: dict[tuple[str, int], dict] = {}
    fetched: set[tuple[str, int]] = set()
    texts: list[str] = []

    def count(content: str, only: Optional[str] = None) -> None:
        for suffix, block in _BLOCK_RE.findall(content):
            tag = _CHANNELS[suffix]
            if only is not None and tag != only:
                continue
            for line in block.splitlines():
                m = _ITEM_RE.match(line.strip("\r"))
                if not m:
                    continue
                key = ("user" if m.group(1) else "project", int(m.group(2)))
                rec = inj.setdefault(key, {"injected": 0, "tokens": 0, "by_channel": {}})
                tokens = count_tokens(line)
                rec["injected"] += 1
                rec["tokens"] += tokens
                ch = rec["by_channel"].setdefault(tag, {"injected": 0, "tokens": 0})
                ch["injected"] += 1
                ch["tokens"] += tokens

    for entry in _entries(lines):
        etype = entry.get("type")
        if etype == "attachment":
            for content in _injection_texts(entry):
                if "<memguard" in content:
                    count(content)
        elif etype == "user":
            for block in _tool_results(entry):
                count(_gate_text(block), only="gate")
        elif etype == "assistant":
            content = (entry.get("message") or {}).get("content")
            if isinstance(content, str):
                texts.append(content)
                continue
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    texts.append(block.get("text") or "")
                elif (block.get("type") == "tool_use"
                        and str(block.get("name", "")).endswith(("memory_get", "memory_query"))):
                    args = block.get("input") or {}
                    try:
                        mid = int(args.get("id"))
                    except (TypeError, ValueError):
                        continue
                    fetched.add((args.get("scope") or "project", mid))
    blob = " ".join(texts).lower()
    out: dict[tuple[str, int], dict] = {}
    for key, rec in inj.items():
        if key in fetched:
            used = 2
        else:
            content = resolve_content(*key)
            used = 1 if (content and _overlaps(content, blob)) else 0
        out[key] = {**rec, "used": used}
    return out


# --------------------------------------------------------------------------- #
# behaviour: what the agent did where memory should have helped
# --------------------------------------------------------------------------- #

_NO_HITS = "No matching memories"
_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def _tool_uses(entry: dict) -> list[dict]:
    content = (entry.get("message") or {}).get("content")
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]


def misses(lines: list[str]) -> list[dict]:
    """Where the agent had to go looking, in one session.

    Two kinds, both things automatic delivery should have made unnecessary:
      * `empty` — a manual search that came back with nothing. Either the
        store has no answer or search failed to find one; the query is the
        agent's own statement of what it needed, which is what makes it worth
        replaying against the store.
      * `fetch` — a memory pulled by id that no channel had delivered before
        in this session: one the agent knew to ask for but was not shown.
    Each carries the user's last prompt for context — not as a query: on this
    project's transcripts those prompts were continuations ("yes, go on") or
    empty, which is why they are not turned into benchmark probes.
    """
    out: list[dict] = []
    delivered: set[tuple[str, int]] = set()
    searches: dict[str, str] = {}
    prompt = ""

    def deliver(content: str) -> None:
        for _suffix, block in _BLOCK_RE.findall(content):
            for line in block.splitlines():
                m = _ITEM_RE.match(line.strip("\r"))
                if m:
                    delivered.add(("user" if m.group(1) else "project", int(m.group(2))))

    for entry in _entries(lines):
        etype = entry.get("type")
        if etype == "attachment":
            for content in _injection_texts(entry):
                deliver(content)
        elif etype == "user":
            text = _prompt_text((entry.get("message") or {}).get("content"))
            if text:
                prompt = text
            for block in _tool_results(entry):
                deliver(_gate_text(block))
                query = searches.pop(str(block.get("tool_use_id")), None)
                if query is not None and _NO_HITS in _result_text(block):
                    out.append({"kind": "empty", "query": query, "prompt": prompt})
        elif etype == "assistant":
            for use in _tool_uses(entry):
                if not str(use.get("name", "")).endswith(
                        ("memory_query", "memory_search", "memory_get")):
                    continue
                args = use.get("input") or {}
                if args.get("id") is not None:
                    try:
                        key = (args.get("scope") or "project", int(args["id"]))
                    except (TypeError, ValueError):
                        continue
                    if key not in delivered:
                        out.append({"kind": "fetch", "scope": key[0], "memory_id": key[1],
                                    "prompt": prompt})
                        delivered.add(key)
                elif args.get("query"):
                    searches[str(use.get("id"))] = str(args["query"])
    return out


def gate_outcomes(lines: list[str]) -> list[dict]:
    """What the agent did after each deja-vu refusal, in one session.

    The gate holds an edit back once and shows the dead end recorded for the
    file. Whether that changed anything is visible in the next edit of the
    same file:
      * `repeated`  — the identical edit again: the dead end did not apply
        (or was ignored);
      * `revised`   — a different edit: the agent changed what it was doing;
      * `abandoned` — the file was not edited again in this session.
    Only `revised` and `abandoned` are behaviour the memory may have caused,
    and neither proves it did — but a gate that only ever scores `repeated`
    costs a round-trip per file and buys nothing.
    """
    uses: dict[str, dict] = {}
    waiting: dict[str, dict] = {}  # file -> gate whose next edit decides the outcome
    out: list[dict] = []
    for entry in _entries(lines):
        etype = entry.get("type")
        if etype == "assistant":
            for use in _tool_uses(entry):
                if use.get("name") not in _EDIT_TOOLS:
                    continue
                args = use.get("input") or {}
                fp = args.get("file_path") or args.get("notebook_path") or ""
                uses[str(use.get("id"))] = {"file": fp, "input": args}
                # any later identical edit settles it; a different one is only
                # "revised" until then — a batch of edits to one file sends the
                # sibling edits through before the held one is repeated
                gate = waiting.get(fp)
                if gate is not None:
                    if args == gate["input"]:
                        gate["outcome"] = "repeated"
                        del waiting[fp]
                    else:
                        gate["outcome"] = "revised"
        elif etype == "user":
            for block in _tool_results(entry):
                text = _gate_text(block)
                use = uses.get(str(block.get("tool_use_id")))
                if use is None or "<memguard-gate>" not in text:
                    continue
                ids = [int(m.group(2)) for line in text.splitlines()
                       if (m := _ITEM_RE.match(line.strip("\r")))]
                gate = {"file": use["file"], "memory_ids": ids, "input": use["input"],
                        "outcome": "abandoned"}
                out.append(gate)
                waiting[use["file"]] = gate
    return [{k: g[k] for k in ("file", "memory_ids", "outcome")} for g in out]


def _recent(root: Path, max_files: int) -> list[list[str]]:
    tdir = transcript_dir(root)
    if not tdir.is_dir():
        return []
    try:
        files = sorted(tdir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime,
                       reverse=True)[:max_files]
    except OSError:
        return []
    out = []
    for f in files:
        try:
            out.append(f.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            continue
    return out


def format_behaviour(root: Path, *, max_files: int = 20) -> str:
    """ASCII-only: misses and gate outcomes over the newest transcripts.
    Computed from the transcripts on each call — nothing here is stored."""
    sessions = _recent(root, max_files)
    found = [m for lines in sessions for m in misses(lines)]
    gates = [g for lines in sessions for g in gate_outcomes(lines)]
    empty = [m for m in found if m["kind"] == "empty"]
    fetch = [m for m in found if m["kind"] == "fetch"]
    lines = [f"Behaviour over {len(sessions)} session(s):",
             f"  manual searches that found nothing: {len(empty)}"]
    for m in empty[:10]:
        lines.append(f"    ? {' '.join(m['query'].split())[:90]}")
    lines.append(f"  memories fetched by id without having been delivered: {len(fetch)}")
    for m in fetch[:10]:
        tag = "" if m["scope"] == "project" else "[user] "
        lines.append(f"    {tag}#{m['memory_id']}  after: "
                     f"{' '.join(m['prompt'].split())[:60] or '(no prompt)'}")
    lines.append(f"  deja-vu gate refusals: {len(gates)}")
    if gates:
        tally = {k: sum(1 for g in gates if g["outcome"] == k)
                 for k in ("revised", "abandoned", "repeated")}
        lines.append(f"    revised {tally['revised']}, abandoned {tally['abandoned']}, "
                     f"repeated unchanged {tally['repeated']}")
        for g in gates[:10]:
            ids = ", ".join(f"#{i}" for i in g["memory_ids"]) or "?"
            lines.append(f"    {g['outcome']:<9} {Path(g['file']).name}  ({ids})")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# work-state extraction (WP6 stage 3: PreCompact insurance)
# --------------------------------------------------------------------------- #

_MAX_FILES = 5


def _prompt_text(content) -> str:
    """Plain text of a user entry; '' for tool-result-only or wrapper entries."""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(b.get("text") or "" for b in content
                        if isinstance(b, dict) and b.get("type") == "text")
    else:
        return ""
    text = text.strip()
    # command wrappers, hook echoes and caveat preambles are not the user's task
    if not text or text.startswith("<") or text.startswith("Caveat:"):
        return ""
    return text


def work_state(lines: list[str]) -> dict:
    """Model-free work-state snapshot of a session transcript.

    Returns {last_prompt, files, started_at}: the newest real user prompt (the
    task in the user's own words), the most recently edited files, and the
    session's first timestamp (so callers can tell whether a handoff was
    already updated during this session).
    """
    last_prompt = ""
    files: list[str] = []
    started_at = ""
    for raw in lines:
        try:
            entry = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        if not started_at and entry.get("timestamp"):
            started_at = str(entry["timestamp"])
        etype = entry.get("type")
        if etype == "user":
            text = _prompt_text((entry.get("message") or {}).get("content"))
            if text:
                last_prompt = text
        elif etype == "assistant":
            content = (entry.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if (isinstance(block, dict) and block.get("type") == "tool_use"
                        and block.get("name") in _EDIT_TOOLS):
                    fp = (block.get("input") or {}).get("file_path")
                    if fp:
                        if fp in files:
                            files.remove(fp)
                        files.append(fp)  # most recent last
    return {"last_prompt": last_prompt, "files": files[-_MAX_FILES:],
            "started_at": started_at}


# --------------------------------------------------------------------------- #
# scanning + storage
# --------------------------------------------------------------------------- #

def db_resolver(conn: sqlite3.Connection) -> Resolver:
    """Memory content by (scope, id): project from *conn*, user from ~/.memguard."""
    cache: dict[tuple[str, int], Optional[str]] = {}

    def resolve(scope: str, mid: int) -> Optional[str]:
        key = (scope, mid)
        if key in cache:
            return cache[key]
        content = None
        if scope == "project":
            row = conn.execute("SELECT content FROM memories WHERE id = ?", (mid,)).fetchone()
            content = row["content"] if row else None
        else:
            from memguard import scopes  # noqa: PLC0415 - avoid import cycle at module load
            uc = scopes.user_conn()
            if uc is not None:
                try:
                    row = uc.execute("SELECT content FROM memories WHERE id = ?",
                                     (mid,)).fetchone()
                    content = row["content"] if row else None
                finally:
                    uc.close()
        cache[key] = content
        return content

    return resolve


def scan_project(conn: sqlite3.Connection, root: Path, *, max_files: int = 20,
                 resolve_content: Optional[Resolver] = None) -> tuple[int, int]:
    """Mine the *max_files* most recent transcripts; returns (scanned, skipped).

    Idempotent: a file whose size matches the last scan is skipped; a grown
    file is reparsed and its session rows replaced wholesale.
    """
    tdir = transcript_dir(root)
    if not tdir.is_dir():
        return (0, 0)
    resolve = resolve_content or db_resolver(conn)
    try:
        files = sorted(tdir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime,
                       reverse=True)[:max_files]
    except OSError:
        return (0, 0)
    scanned = skipped = 0
    for f in files:
        sid = f.stem
        try:
            size = f.stat().st_size
        except OSError:
            continue
        prev = conn.execute("SELECT file_size FROM roi_scans WHERE session_id = ?",
                            (sid,)).fetchone()
        if prev is not None and prev["file_size"] == size:
            skipped += 1
            continue
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        results = parse_transcript(lines, resolve)
        conn.execute("DELETE FROM recall_roi WHERE session_id = ?", (sid,))
        # One row per channel. `used` is a session-wide signal, so both rows of
        # a memory that arrived twice carry the same verdict: the transcript
        # shows that the agent used the memory, never which delivery it read.
        conn.executemany(
            "INSERT INTO recall_roi "
            "(session_id, scope, memory_id, channel, injected, used, tokens) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(sid, scope, mid, channel, per["injected"], rec["used"], per["tokens"])
             for (scope, mid), rec in results.items()
             for channel, per in rec["by_channel"].items()])
        conn.execute(
            "INSERT INTO roi_scans (session_id, file_size) VALUES (?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET file_size = excluded.file_size, "
            "scanned_at = datetime('now')", (sid, size))
        conn.commit()
        scanned += 1
    return scanned, skipped


# --------------------------------------------------------------------------- #
# aggregates
# --------------------------------------------------------------------------- #

def zero_roi(conn: sqlite3.Connection, min_injections: int) -> set[tuple[str, int]]:
    """(scope, id) pairs injected at least *min_injections* times, never used."""
    return {(r["scope"], r["memory_id"]) for r in conn.execute(
        "SELECT scope, memory_id FROM recall_roi GROUP BY scope, memory_id "
        "HAVING SUM(injected) >= ? AND MAX(used) = 0", (min_injections,))}


def zero_roi_memories(conn: sqlite3.Connection, min_injections: int,
                      *, scope: str = "project") -> list[sqlite3.Row]:
    """Full memory rows for zero_roi() ids in *scope* (WP: ROI auto-archival,
    memory #27 priority 2). Genuine dead weight - repeatedly injected, never
    consumed - as opposed to `memory.gc_candidates`' age/access_count check,
    which access_count alone cannot see: a memory re-injected every session
    keeps bumping access_count even if the agent never actually used it, so
    it never ages out under the plain access-based check.
    """
    dead_ids = [mid for s, mid in zero_roi(conn, min_injections) if s == scope]
    if not dead_ids:
        return []
    marks = ",".join("?" * len(dead_ids))
    return conn.execute(
        f"SELECT * FROM memories WHERE id IN ({marks}) ORDER BY id", dead_ids).fetchall()


def summary_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT scope, memory_id, COUNT(*) AS sessions, SUM(injected) AS injected, "
        "SUM(used > 0) AS used_sessions, MAX(used) AS best_signal, "
        "SUM(tokens) AS tokens, "
        "SUM(CASE WHEN used = 0 THEN tokens ELSE 0 END) AS wasted "
        "FROM recall_roi GROUP BY scope, memory_id "
        "ORDER BY wasted DESC, injected DESC").fetchall()


def channel_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Per-channel totals: what each retrieval path delivered and how it landed.

    The point of the split is that the two channels answer to different
    designs — recall picks by similarity to a prompt, the anchor channel by the
    file being edited — so a channel that injects a lot and is never read is a
    finding about that channel, not about the memories it happened to carry.
    """
    return conn.execute(
        "SELECT channel, COUNT(DISTINCT scope || ':' || memory_id) AS memories, "
        "SUM(injected) AS injected, SUM(tokens) AS tokens, "
        "SUM(CASE WHEN used = 0 THEN tokens ELSE 0 END) AS wasted, "
        "SUM(CASE WHEN used > 0 THEN injected ELSE 0 END) AS used_injections "
        "FROM recall_roi GROUP BY channel ORDER BY injected DESC").fetchall()


def format_summary(conn: sqlite3.Connection,
                   resolve_content: Optional[Resolver] = None) -> str:
    """ASCII-only summary (Windows consoles mangle anything fancier)."""
    rows = summary_rows(conn)
    if not rows:
        return "Recall ROI: no scanned injections yet (run some sessions, then `memguard roi`)."
    resolve = resolve_content or db_resolver(conn)
    total_inj = sum(r["injected"] for r in rows)
    total_tok = sum(r["tokens"] for r in rows)
    wasted = sum(r["wasted"] for r in rows)
    used_n = sum(1 for r in rows if r["used_sessions"])
    lines = [f"Recall ROI: {total_inj} injection(s) of {len(rows)} memorie(s); "
             f"{used_n}/{len(rows)} ever used; ~{total_tok} tokens injected, "
             f"~{wasted} wasted"]
    chans = channel_rows(conn)
    if len(chans) > 1:
        lines.append("  by channel:")
        for c in chans:
            share = (c["used_injections"] / c["injected"]) if c["injected"] else 0
            lines.append(f"    {c['channel']:<8} {c['injected']:>4} injection(s) of "
                         f"{c['memories']} memorie(s), ~{c['tokens']} tokens, "
                         f"{share:.0%} landed in a session that used them")
    dead = [r for r in rows if not r["used_sessions"]]
    if dead:
        lines.append("  injected but never used:")
        for r in dead[:5]:
            tag = "" if r["scope"] == "project" else "[user] "
            snippet = " ".join((resolve(r["scope"], r["memory_id"]) or "(deleted)").split())[:60]
            lines.append(f"    {tag}#{r['memory_id']} {r['injected']}x, "
                         f"~{r['wasted']} tokens: {snippet}")
    live = [r for r in rows if r["used_sessions"]]
    if live:
        lines.append("  used after injection:")
        for r in sorted(live, key=lambda r: -r["used_sessions"])[:5]:
            tag = "" if r["scope"] == "project" else "[user] "
            how = "fetched by id" if r["best_signal"] == 2 else "content overlap"
            lines.append(f"    {tag}#{r['memory_id']} in {r['used_sessions']}/"
                         f"{r['sessions']} session(s) ({how})")
    return "\n".join(lines)
