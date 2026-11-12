"""Hook dispatcher: one entry point for every CLI hook event.

`memguard hook <event>` reads the hook payload (JSON) from stdin and returns:
  exit 0 — allow; stdout may inject context (SessionStart / UserPromptSubmit)
  exit 2 — block; stderr explains why (PreToolUse denies the call, Stop keeps
           the agent working)

Design rules:
  * fail-open — an internal error must never brick the user's session;
  * fast + model-free — recall is local FTS, no network, no tokens burned
    deciding what to remember;
  * silent when there is nothing to say — no noise in every prompt.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Optional

from memguard import (
    __version__,
    db,
    hygiene,
    memory,
    report,
    roi,
    rules,
    scopes,
    share,
    verify,
    worklog,
)
from memguard.config import load_config
from memguard.embed import EmbedError, rerank
from memguard.rules import _rel_posix  # one definition of "path relative to the repo"
from memguard.stdio import force_utf8_stdio
from memguard.tokens import count_tokens

EVENTS = ("pre-tool-use", "post-tool-use", "stop", "session-start",
          "subagent-start", "user-prompt-submit", "pre-compact")

# Heartbeat only these — they already touch the DB on every call regardless
# (session/prompt/stop/compact handlers all open a connection), so recording
# a proof-of-life row is free. pre-tool-use/post-tool-use stay excluded, but
# the reason has narrowed: since the evidence trail (action_log) that path is
# no longer DB-free, so the argument is now redundancy, not latency — a
# heartbeat row would restate what action_log already proves on every call.
_HEARTBEAT_EVENTS = {"session-start", "subagent-start", "user-prompt-submit",
                     "stop", "pre-compact"}


def _root_for(payload: dict) -> Optional[Path]:
    cwd = payload.get("cwd")
    return db.find_root(Path(cwd) if cwd else None)


def _connect(root: Optional[Path]):
    if root is None:
        raise FileNotFoundError("no .memguard directory")
    return db.connect(root / db.DIR_NAME / db.DB_NAME, create=False)


def _record_fired_ids(root: Optional[Path], rule_ids: list[str], kind: str) -> None:
    """Log firings for `memguard report`; never let it break the hook.
    The whole body is guarded: a corrupt DB raising sqlite3.DatabaseError here
    must not turn an already-made BLOCK verdict into an ALLOW."""
    try:
        conn = _connect(root)
        try:
            for rid in rule_ids:
                report.record_rule_event(conn, rid, kind)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - reporting must not affect enforcement
        pass


def _record_rule_fires(root: Optional[Path], reasons: list[str], kind: str) -> None:
    """Log each fired rules.yaml rule, named in its own reason text."""
    ids = (rules.rule_id_of(reason) for reason in reasons)
    _record_fired_ids(root, [rid for rid in ids if rid], kind)


def _record_action(root: Optional[Path], payload: dict, decision: str,
                   reason: Optional[str], cfg: dict) -> int:
    """Evidence trail for one guarded tool call. Guarded like `_record_rule_fires`:
    the verdict is already made when this runs, and a failed log must never
    change it. Returns consecutive `block` count on the same (tool, target)."""
    tool = payload.get("tool_name") or ""
    if not tool:
        return 0  # synthetic probe (e.g. doctor._check_hook_latency `{}`)
    evidence = cfg.get("evidence") or {}
    if not evidence.get("enabled", True):
        return 0
    try:
        limit = int(evidence.get("detail_chars", 200))
        target = report.action_target(payload.get("tool_input") or {}, limit)
        conn = _connect(root)
        try:
            report.record_action(conn, tool, decision,
                                 rule_id=rules.rule_id_of(reason) if reason else None,
                                 target=target)
            if decision == "block":
                return report.consecutive_blocks(conn, tool, target)
            return 0
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - the trail must not affect enforcement
        return 0


def _record_heartbeat(root: Optional[Path], event: str, client: Optional[str]) -> None:
    """Silent proof-of-life, guarded like `_record_rule_fires` — a broken
    heartbeat write must never turn a working hook into a failing one."""
    if event not in _HEARTBEAT_EVENTS:
        return
    try:
        conn = _connect(root)
        try:
            conn.execute(
                "INSERT INTO hook_heartbeat (event, client, last_seen_at, version, count) "
                "VALUES (?, ?, datetime('now'), ?, 1) "
                "ON CONFLICT (event, client) DO UPDATE SET "
                "last_seen_at = excluded.last_seen_at, version = excluded.version, "
                "count = hook_heartbeat.count + 1",
                (event, client or "", __version__))
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - heartbeat must not affect enforcement
        pass


def _max_memory_id(conn) -> int:
    return int(conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM memories").fetchone()["m"])


def session_index(root: Optional[Path], payload: dict, *, client: Optional[str] = None) -> str:
    """Micro-index injected at session start: counts + top hooks, ~250 tokens.

    Deliberately NOT the whole memory — the agent pulls details on demand via
    the `memory_query` MCP tool. That is the token economy.

    Each line carries its `#id` for two reasons: the agent can fetch that one
    memory instead of searching for it again, and ROI can attribute the
    injection. Without the id this channel costs tokens that no metric ever
    sees — measured at ~20% of everything injected before the ids went in.

    WP7/K1 delta mode: the first session seen for *client* still gets this
    full summary (top memories by usage). Every later session from the same
    client only sees what's genuinely NEW since then — the "most used" list
    barely moves between sessions and repeating it is pure token waste.
    """
    cfg = load_config(root)
    if not cfg["session_start"].get("enabled", True):
        return ""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return ""
    try:
        st = memory.stats(conn)
        if not st["total"]:
            return ""
        budget = int(cfg["session_start"].get("budget_tokens", 250))
        types = ", ".join(f"{k}: {v}" for k, v in st["by_type"].items())
        key = client or "default"
        wm = worklog.get_watermark(conn, key) if cfg["session_start"].get("delta", True) else None
        # worklog_index() (called first at session-start) may already have
        # inserted this client's row for its OWN hash tracking, with
        # last_memory_id still NULL - that must still count as "never sent
        # the memory index to this client", not as an established watermark.
        seen_before = wm is not None and wm["last_memory_id"] is not None
        max_id = _max_memory_id(conn)

        if seen_before:
            last_id = int(wm["last_memory_id"] or 0)
            worklog.set_watermark(conn, key, last_memory_id=max_id)
            new_rows = conn.execute(
                "SELECT id, type, content FROM memories WHERE id > ? ORDER BY id",
                (last_id,)).fetchall()
            if not new_rows:
                return (f"<memguard>{st['total']} persistent memories ({types}), "
                        f"none new since your last session here. Search with "
                        f"`memory_query` before assuming.</memguard>")
            lines = [f"<memguard>{len(new_rows)} new memories since your last "
                    f"session here ({st['total']} total: {types}). Search with "
                    f"`memory_query` before assuming:"]
            used = count_tokens(lines[0])
            for r in new_rows:
                snippet = " ".join(r["content"].split())
                if len(snippet) > 120:
                    snippet = snippet[:119] + "…"
                line = f"- #{r['id']} [{r['type']}] {snippet}"
                t = count_tokens(line)
                if used + t > budget:
                    break
                lines.append(line)
                used += t
            lines.append("</memguard>")
            return "\n".join(lines)

        top = int(cfg["session_start"].get("top", 5))
        lines = [
            f"<memguard>This project has {st['total']} persistent memories ({types}).",
            "Search them with the `memory_query` MCP tool (or `memguard search`) "
            "before assuming; save new decisions with `memory_add`. Recent/most used:",
        ]
        used = sum(count_tokens(ln) for ln in lines)
        rows = conn.execute(
            "SELECT id, type, content FROM memories "
            "ORDER BY access_count DESC, created_at DESC LIMIT ?", (top,))
        for r in rows.fetchall():
            snippet = " ".join(r["content"].split())
            if len(snippet) > 120:
                snippet = snippet[:119] + "…"
            line = f"- #{r['id']} [{r['type']}] {snippet}"
            t = count_tokens(line)
            if used + t > budget:
                break
            lines.append(line)
            used += t
        lines.append("</memguard>")
        worklog.set_watermark(conn, key, last_memory_id=max_id)
        return "\n".join(lines)
    finally:
        conn.close()


def worklog_index(root: Optional[Path], payload: dict, *, client: Optional[str] = None) -> str:
    """Handoff + open questions injected at session start (before the memory
    micro-index): the actionable work state the last session left behind.

    WP7/K1 delta mode: identical rendered text as the one already sent to
    this client is silently dropped instead of resent — a mid-task session
    where nothing changed costs zero tokens here.
    """
    cfg = load_config(root)
    if not cfg["session_start"].get("enabled", True):
        return ""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return ""
    try:
        block = worklog.render_block(
            conn, budget=int(cfg["session_start"].get("budget_tokens", 250)))
        if not block:
            return ""
        if not cfg["session_start"].get("delta", True):
            return block
        key = client or "default"
        digest = hashlib.sha256(block.encode("utf-8")).hexdigest()[:16]
        wm = worklog.get_watermark(conn, key)
        unchanged = wm is not None and wm["worklog_hash"] == digest
        worklog.set_watermark(conn, key, worklog_hash=digest)
        return "" if unchanged else block
    finally:
        conn.close()


# Pointer style: a memory short enough to inject whole costs less than a
# pointer + a fetch-by-id round-trip; longer ones get a snippet + fetch hint.
_INLINE_MAX_CHARS = 160
_SNIPPET_CHARS = 100


def _recall_line(row: dict, style: str) -> str:
    tag = "" if row["scope"] == "project" else "[user] "
    content = memory.display(row)
    head = f"- {tag}#{row['id']} [{row['type']}] "
    if style != "pointer" or len(content) <= _INLINE_MAX_CHARS:
        return head + content
    hint = (f"memory_query({row['id']})" if row["scope"] == "project"
            else f"memory_query({row['id']}, scope='user')")
    return head + content[:_SNIPPET_CHARS].rstrip() + f"... -> {hint}"


# WP7/K2: prompts made ENTIRELY of these words carry no retrieval-worthy
# content regardless of length ("ok, dzieki, kontynuuj" is 22 chars - past
# min_prompt_chars, but still zero-value) - PL + EN continuation/ack cues.
_CONFIRM_WORDS = {
    "tak", "nie", "ok", "okej", "okay", "dobra", "dobrze", "spoko", "super",
    "dzieki", "dzięki", "dziekuje", "dziękuję", "prosze", "proszę",
    "kontynuuj", "kontynyuj", "dalej", "jasne", "zgoda", "wporzadku",
    "wporządku", "git", "spox",
    "yes", "yep", "yup", "no", "nope", "sure", "please", "continue", "go",
    "on", "next", "thanks", "thank", "you", "got", "it", "sounds", "good",
    "great", "perfect", "cool", "alright", "fine",
}
_WORD_RE = re.compile(r"[a-ząćęłńóśźż]+", re.IGNORECASE)


def _is_confirmation_only(prompt: str, max_chars: int) -> bool:
    """Whole prompt is nothing but confirmation/continuation words. A
    stronger gate than the raw min_prompt_chars cutoff: catches short
    acknowledgements that are still long enough to slip past it."""
    if len(prompt) > max_chars:
        return False
    words = _WORD_RE.findall(prompt.lower())
    if not words:
        return False
    return all(w in _CONFIRM_WORDS for w in words)


# WP7/K3: cheap word-Jaccard (same idiom as capture.py's dedup) used as an
# MMR-lite redundancy check - no extra embedding call needed, since the two
# kept hits' own text is already in hand.
def _word_set(text: str) -> set[str]:
    return {w for w in re.findall(r"[\w][\w-]{2,}", text.lower())}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# WP7/K5: capped so a handful of long memories don't blow up the rerank
# payload/latency - relevance lives mostly in the opening of a memory anyway
# (same reasoning as memory._EMBED_MAX_CHARS, kept independent since the
# rerank model's own limits are unrelated to the embedding model's).
_RERANK_MAX_CHARS = 2000


def _rerank_hits(prompt: str, hits: list[dict], *, cfg: dict) -> Optional[list[dict]]:
    """Re-score *hits* with the NIM reranker; None on any failure - the
    caller keeps its existing cosine order. Reranking is precision polish,
    never a hard dependency of recall (fail-open, same as embeddings)."""
    rc = cfg["recall"].get("rerank", {})
    try:
        scores = rerank(prompt, [h["content"][:_RERANK_MAX_CHARS] for h in hits], cfg=cfg,
                        timeout=float(rc.get("timeout_s", 3)))
    except EmbedError:
        return None
    if scores is None:
        return None
    return [h for h, _s in sorted(zip(hits, scores), key=lambda p: p[1], reverse=True)]


def recall_block(root: Optional[Path], payload: dict) -> str:
    """Automatic per-prompt recall: the user's prompt is the search query.

    Everything injected here stays in the conversation and is resent with
    every later prompt, so the design goal is precision, not coverage:

      * vector mode (default when an embedding provider is configured) only
        injects hits above `recall.min_score` — weak matches mean silence;
      * pointer style injects id + snippet, the agent pulls full text on
        demand via the `memory_query` MCP tool;
      * session dedup never injects the same memory twice into one session.

    Without embeddings this degrades to the local FTS recall (mode: auto),
    still model-free and offline. Explicit `mode: vector` prefers silence
    over an FTS fallback when the embedding call fails.
    """
    cfg = load_config(root)
    rc = cfg["recall"]
    if not rc.get("enabled", True):
        return ""
    prompt = (payload.get("prompt") or "").strip()
    if (len(prompt) < int(rc.get("min_prompt_chars", 12)) or prompt.startswith("/")
            or (rc.get("skip_confirmations", True)
                and _is_confirmation_only(prompt, int(rc.get("skip_max_chars", 40))))):
        return ""
    limit = int(rc.get("limit", 3))
    mode = str(rc.get("mode", "auto"))

    min_score = float(rc.get("min_score", 0.45))
    rerank_cfg = rc.get("rerank", {})
    rerank_on = bool(rerank_cfg.get("enabled", True))
    # WP7/K5: widen the cosine pool when reranking is on, so a reranker has
    # more than `limit` candidates to actually choose from - narrowing to
    # `limit` up front would defeat the point.
    fetch_limit = max(limit, int(rerank_cfg.get("pool", 10))) if rerank_on else limit
    hits: Optional[list[dict]] = None
    is_vector = False
    if mode in ("auto", "vector"):
        hits = scopes.recall_hits(root, prompt, cfg=cfg, limit=fetch_limit,
                                  min_score=min_score)
        if hits is None and mode == "vector":
            return ""  # explicit vector mode: silence beats junk
        is_vector = hits is not None
    if hits is None:
        hits = scopes.search(root, prompt, mode="fts", limit=limit,
                             cfg=cfg, scope="both", touch=False, match_any=True)
    if not hits:
        return ""
    if is_vector and rerank_on and hits:
        # Only pay for the rerank round-trip when cosine's own top pick is
        # weak (the "uncertain zone") - a clearly-strong top hit means cosine
        # is already trustworthy and reranking would just add latency.
        margin = float(rerank_cfg.get("margin", 0.15))
        if hits[0]["score"] < min_score + margin:
            reranked = _rerank_hits(prompt, hits, cfg=cfg)
            if reranked is not None:
                hits = reranked
    hits = hits[:limit]

    session_id = str(payload.get("session_id") or "")
    dedup = bool(session_id) and rc.get("dedup", True)
    pconn = None
    try:
        pconn = _connect(root)
    except FileNotFoundError:
        pass
    try:
        if pconn is not None and is_vector:
            # ROI feedback: a memory that keeps being injected and never used
            # must clear a higher bar than a fresh one.
            rcfg = cfg["roi"]
            penalty = float(rcfg.get("penalty", 0.05))
            if rcfg.get("enabled", True) and penalty > 0:
                dead = roi.zero_roi(pconn, int(rcfg.get("min_injections", 3)))
                if dead:
                    hits = [h for h in hits
                            if (h["scope"], h["id"]) not in dead
                            or h["score"] >= min_score + penalty]
        if pconn is not None and dedup:
            seen = memory.recalled(pconn, session_id)
            hits = [h for h in hits if (h["scope"], h["id"]) not in seen]
        if not hits:
            return ""

        budget = int(rc.get("budget_tokens", 500))
        style = str(rc.get("style", "pointer"))
        header = "<memguard-recall>Possibly relevant memory (project + your ~/.memguard):"
        used = count_tokens(header)

        rendered = [(h, _recall_line(h, style)) for h in hits]
        rendered = [(h, line, count_tokens(line)) for h, line in rendered]

        # WP7/K3: budget-aware packing. Vector mode carries a real cosine
        # score, so select by score-per-token first - a cluster of long,
        # similar hits would otherwise crowd the budget and starve a short,
        # equally relevant one. FTS fallback has no score to divide by, so
        # it keeps its rank order (unchanged from before this change).
        order = (sorted(rendered, key=lambda r: r[0]["score"] / max(r[2], 1), reverse=True)
                if is_vector else rendered)
        redundancy_threshold = float(rc.get("redundancy_threshold", 0.6))

        kept_ids: set[tuple[str, int]] = set()
        kept_words: list[set[str]] = []
        for h, line, t in order:
            if used + t > budget:
                continue  # a later, smaller candidate may still fit
            words = _word_set(line)
            if is_vector and any(_jaccard(words, kw) > redundancy_threshold
                                 for kw in kept_words):
                continue  # near-duplicate of an already-kept hit
            used += t
            kept_ids.add((h["scope"], h["id"]))
            kept_words.append(words)
        if not kept_ids:
            return ""

        # output stays in original best-first order regardless of pack order
        lines = [header] + [line for h, line, _t in rendered
                            if (h["scope"], h["id"]) in kept_ids]
        kept = [(h["scope"], h["id"]) for h, _line, _t in rendered
               if (h["scope"], h["id"]) in kept_ids]
        if pconn is not None and dedup:
            memory.log_recall(pconn, session_id, kept)
        scopes.touch_hits(root, kept)
        lines.append("</memguard-recall>")
        return "\n".join(lines)
    finally:
        if pconn is not None:
            pconn.close()


# A grep: anchor is matched against the edited file's text; skip files big
# enough that scanning them on every edit would be felt.
_ANCHOR_GREP_MAX_BYTES = 200_000


def _anchor_matches(anchor: str, path: Path, rel: str, name: str) -> bool:
    """True when *anchor* points at the file that was just edited.

    Same two anchor forms `doctor.anchor_orphaned` resolves, read in the
    opposite direction — there the question is "does this anchor still resolve
    to anything?", here it is "does it resolve to *this* file?":
      * `grep:<regex>` — a content anchor, matched against the file's text;
      * anything else — a path glob, matched against the repo-relative path
        and the bare filename (the idiom `rules.py` uses for its globs), plus
        a plain equality check for the absolute anchors agents do save.
    """
    anchor = (anchor or "").strip()
    if not anchor:
        return False
    if anchor.startswith("grep:"):
        try:
            rx = re.compile(anchor[len("grep:"):])
        except re.error:
            return False
        try:
            if path.stat().st_size > _ANCHOR_GREP_MAX_BYTES:
                return False
            return rx.search(path.read_text(encoding="utf-8", errors="ignore")) is not None
        except OSError:
            return False
    pat = anchor.replace("\\", "/")
    if rel == pat or name == pat or path.as_posix() == pat:
        return True
    candidates = [pat, pat[3:]] if pat.startswith("**/") else [pat]
    return any(fnmatch.fnmatch(rel, c) or fnmatch.fnmatch(name, c) for c in candidates)


def anchor_block(root: Optional[Path], payload: dict) -> str:
    """Path surfacing (PostToolUse): the file just edited is the query.

    Per-prompt recall can only fire when the *prompt* resembles the memory, so
    a root cause recorded about `db.py` stays silent while the agent quietly
    rewrites `db.py`. An anchor is the one field tying a memory to a place in
    the code; matched against the edited path it delivers that memory without
    anyone having to think of searching for it — which is exactly the case
    where negative knowledge ("we tried this, it breaks X") gets lost today.

    Pointer style and the session dedup are load-bearing: a file edited ten
    times in a session costs the tokens once, and the agent pulls the full
    text through `memory_query` only when the snippet looks relevant.
    """
    cfg = load_config(root)["anchor_recall"]
    if not cfg.get("enabled", True) or root is None:
        return ""
    fp = _edited_file(payload)
    if not fp:
        return ""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return ""
    try:
        session_id = str(payload.get("session_id") or "")
        rel, hits = _anchor_hits(conn, root, payload, fp, session_id)
        if not hits:
            return ""
        header = (f"<memguard-anchor>The edit to {rel} went through. Memory "
                  f"anchored to this file (check it before building on this "
                  f"change; if one contradicts the code, the code wins - "
                  f"memory_add supersedes=N):")
        return _anchor_render(conn, cfg, session_id, header, hits,
                              "pointer", "</memguard-anchor>")
    finally:
        conn.close()


def _edited_file(payload: dict) -> str:
    if (payload.get("tool_name") or "") not in rules.EDIT_TOOLS:
        return ""
    tin = payload.get("tool_input") or {}
    return tin.get("file_path") or tin.get("notebook_path") or ""


def _anchor_hits(conn, root: Path, payload: dict, fp: str,
                 session_id: str) -> tuple[str, list]:
    """(repo-relative path, active memories anchored to *fp* not yet delivered
    to this session)."""
    rel = _rel_posix(fp, payload.get("cwd") or str(root))
    rows = memory.anchored(conn, active_only=True)
    if not rows:
        return rel, []
    path = Path(fp)
    hits = [r for r in rows if _anchor_matches(r["anchor"], path, rel, path.name)]
    if session_id:
        # shares the recall dedup table on purpose: a memory already
        # injected by prompt recall this session must not arrive twice
        # through the other channel, and vice versa
        seen = memory.recalled(conn, session_id)
        hits = [r for r in hits if ("project", r["id"]) not in seen]
    return rel, hits


def _anchor_lines(cfg: dict, header: str, hits: list,
                  style: str) -> tuple[list[str], list[tuple[str, int]]]:
    budget = int(cfg.get("budget_tokens", 300))
    used = count_tokens(header)
    lines, kept = [header], []
    for r in hits[:int(cfg.get("limit", 2))]:
        row = dict(r)
        row["scope"] = "project"
        line = _recall_line(row, style)
        tokens = count_tokens(line)
        if used + tokens > budget:
            continue
        used += tokens
        lines.append(line)
        kept.append(("project", r["id"]))
    return lines, kept


def _anchor_render(conn, cfg: dict, session_id: str, header: str, hits: list,
                   style: str, closing: str) -> str:
    lines, kept = _anchor_lines(cfg, header, hits, style)
    if not kept:
        return ""
    if session_id:
        memory.log_recall(conn, session_id, kept)
    memory.touch(conn, [mid for _scope, mid in kept])
    lines.append(closing)
    return "\n".join(lines)


def _edit_text(payload: dict) -> str:
    """Text the edit touches (old + new); empty when the payload only names a path."""
    tin = payload.get("tool_input") or {}
    parts: list[str] = []
    for k in ("old_string", "new_string", "old_text", "new_text", "content", "new_source"):
        v = tin.get(k)
        if isinstance(v, str) and v:
            parts.append(v)
    for ed in tin.get("edits") or []:
        if isinstance(ed, dict):
            for k in ("old_string", "new_string", "old_text", "new_text"):
                v = ed.get(k)
                if isinstance(v, str) and v:
                    parts.append(v)
    return "\n".join(parts)


def _gate_matches(anchor: str, edit_text: str) -> bool:
    """For a `grep:` anchor, the pre-edit gate only holds back an edit whose own
    text matches the pattern — a file-level match is enough for the post-edit
    pointer in `anchor_block`, not for a hard refusal of an unrelated function."""
    anchor = (anchor or "").strip()
    if not anchor.startswith("grep:") or not edit_text:
        return True
    try:
        return re.search(anchor[len("grep:"):], edit_text) is not None
    except re.error:
        return False


def failure_gate(root: Optional[Path], payload: dict) -> str:
    """Deja-vu gate (PreToolUse): a dead end anchored to this file is delivered
    BEFORE the edit, by refusing the first attempt.

    `anchor_block` speaks after the tool ran, which is fine for context but too
    late for a `failure` memory — by then the approach it warns against is
    already on disk. The refusal is one-shot: delivery lands in the same
    session dedup table, so the retry passes and PostToolUse stays silent
    about the same memory. Without a session id nothing can be deduped and
    the gate would refuse forever, so it stays out of the way instead.
    """
    cfg = load_config(root)["anchor_recall"]
    if (root is None or not cfg.get("enabled", True)
            or not cfg.get("pre_edit_failures", True)):
        return ""
    fp = _edited_file(payload)
    session_id = str(payload.get("session_id") or "")
    if not fp or not session_id:
        return ""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return ""
    try:
        rel, hits = _anchor_hits(conn, root, payload, fp, session_id)
        edit_text = _edit_text(payload)
        hits = [r for r in hits
                if r["type"] == "failure" and _gate_matches(r["anchor"], edit_text)]
        if not hits:
            return ""
        header = (f"<memguard-gate>Edit to {rel} held back once: a dead end is "
                  f"recorded for this file. Read it, then repeat the edit if it "
                  f"still stands (it will go through); if the memory contradicts "
                  f"the code, the code wins - memory_add supersedes=N:")
        lines, kept = _anchor_lines(cfg, header, hits, "full")
        if len(kept) < len(hits):
            lines, kept = _anchor_lines(cfg, header, hits, "pointer")
        if not kept:
            return ""
        rest = [r["id"] for r in hits if ("project", r["id"]) not in kept]
        if rest:
            lines.append("also recorded for this file: "
                         + ", ".join(f"memory_query({i})" for i in rest))
        # every hit is logged, shown in full or not: the refusal is one-shot
        # per file, and a leftover would refuse the retry it just promised
        memory.log_recall(conn, session_id, [("project", r["id"]) for r in hits])
        memory.touch(conn, [mid for _scope, mid in kept])
        lines.append("</memguard-gate>")
        return "\n".join(lines)
    finally:
        conn.close()


def _track_taint(root: Optional[Path], payload: dict) -> None:
    """PostToolUse on non-edit tools: note that the session read external
    content, and label a memory saved after that (hygiene.py). The MCP server
    cannot do this itself — only a hook is told which session it runs in."""
    tool = payload.get("tool_name") or ""
    session_id = str(payload.get("session_id") or "")
    if not session_id or root is None:
        return
    if not load_config(root)["hygiene"].get("taint", True):
        return
    if hygiene.is_external(tool):
        conn = _connect(root)
        try:
            hygiene.mark_session(conn, session_id, tool)
        finally:
            conn.close()
        return
    if not hygiene.is_memory_add(tool):
        return
    saved = hygiene.saved_memory(payload.get("tool_response"))
    if saved is None:
        return
    mid, scope = saved
    conn = _connect(root)
    try:
        source = hygiene.session_source(conn, session_id)
        target = scopes.user_conn() if scope == "user" else conn
        if target is None:
            return
        try:
            target.execute(
                "UPDATE memories SET session = COALESCE(session, ?), "
                "tainted = COALESCE(tainted, ?) WHERE id = ?", (session_id, source, mid))
            target.commit()
        finally:
            if target is not conn:
                target.close()
    finally:
        conn.close()


# recall_log sentinel marking "this session was already nudged" — rides the
# existing per-session dedup table instead of adding a one-column table.
_NUDGE_KEY = ("nudge", 0)


def clear_nudge(root: Optional[Path], payload: dict) -> str:
    """One-line /clear reminder when the session transcript grows large.

    /clear is the one context lever that cannot be automated (it is a user
    command), but with the handoff kept fresh it is also free — so once the
    transcript passes nudge.transcript_mb, remind the agent to sync the
    handoff and suggest /clear to the user. At most once per session.
    """
    cfg = load_config(root)["nudge"]
    if not cfg.get("enabled", True):
        return ""
    session_id = str(payload.get("session_id") or "")
    tp = payload.get("transcript_path")
    if not session_id or not tp:
        return ""
    try:
        size_mb = Path(tp).stat().st_size / 1_000_000
    except OSError:
        return ""
    if size_mb < float(cfg.get("transcript_mb", 5.0)):
        return ""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return ""
    try:
        if _NUDGE_KEY in memory.recalled(conn, session_id):
            return ""
        memory.log_recall(conn, session_id, [_NUDGE_KEY])
    finally:
        conn.close()
    return (f"<memguard-nudge>This session's context is large (transcript "
            f"~{size_mb:.0f} MB). Make sure the handoff is current "
            f"(handoff tool), then suggest the user run /clear once the "
            f"current task wraps up - the handoff survives it.</memguard-nudge>")


def pre_compact(root: Optional[Path], payload: dict) -> str:
    """Compaction insurance (WP6 stage 3): snapshot the work state into the
    handoff right before the transcript is summarized away.

    Compaction is where sessions lose the thread — whatever the summary drops
    is gone. The handoff survives it (re-injected at session start), so just
    before compacting we mine the transcript for the last real user task and
    the recently edited files, and store that as handoff progress.

    A handoff already updated *during this session* is fresher and almost
    certainly better written than this extract — never overwrite it. Returns a
    stderr note ("" when nothing was written).
    """
    cfg = load_config(root)
    if not cfg["precompact"].get("enabled", True):
        return ""
    tp = payload.get("transcript_path")
    if tp:
        path = Path(tp)
    else:
        sid = payload.get("session_id")
        if not sid or root is None:
            return ""
        path = roi.transcript_dir(root) / f"{sid}.jsonl"
    if not path.is_file():
        return ""
    state = roi.work_state(path.read_text(encoding="utf-8",
                                          errors="replace").splitlines())
    if not state["last_prompt"] and not state["files"]:
        return ""
    conn = _connect(root)
    try:
        row = worklog.get_handoff(conn)
        # transcript timestamps are ISO-8601 UTC, handoff.updated_at is
        # sqlite's UTC "YYYY-MM-DD HH:MM:SS" — normalize to compare
        started = state["started_at"].replace("T", " ")[:19]
        if row is not None and started and str(row["updated_at"]) >= started:
            return ""
        parts = []
        if state["last_prompt"]:
            task = " ".join(state["last_prompt"].split())
            if len(task) > 160:
                task = task[:159] + "~"
            parts.append(f"task: '{task}'")
        if state["files"]:
            names = ", ".join(Path(f).name for f in state["files"])
            parts.append(f"recently edited: {names}")
        worklog.set_handoff(conn, progress="[pre-compact snapshot] " + "; ".join(parts))
        return "MemGuard: handoff snapshot saved before compaction"
    finally:
        conn.close()


def _roi_autoscan(root: Optional[Path]) -> None:
    """Incremental transcript mining at session start (WP6 ROI loop). Bounded
    by roi.max_files and keyed by file size, so a quiet project costs one
    directory listing; must never slow down or break the session."""
    if root is None:
        return
    try:
        rcfg = load_config(root)["roi"]
        if not rcfg.get("enabled", True) or not rcfg.get("auto_scan", True):
            return
        conn = _connect(root)
        try:
            roi.scan_project(conn, root, max_files=int(rcfg.get("max_files", 20)))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - ROI is best-effort, session start is sacred
        pass


def _share_autoimport(root: Optional[Path]) -> None:
    """Pick up teammates' memories after a pull, before the session index is
    built so they show up in it as new. Guarded: a bad shared file must not
    cost the session its start block."""
    try:
        if root is None or not load_config(root)["share"].get("auto_import", True):
            return
        if not share.shared_path(root).exists():
            return
        conn = _connect(root)
        try:
            share.import_file(conn, root, only_if_changed=True)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - import is a convenience, not a gate
        pass


def _normalize_payload(payload: dict) -> dict:
    """Smooth client payload quirks at the boundary so the rules engine sees
    one shape: Kimi's Edit/Write pass `tool_input.path` where Claude passes
    `file_path` (Bash's `command` matches). Unknown shapes pass through
    untouched — the rules engine then finds nothing to match and allows
    (fail-open)."""
    tin = payload.get("tool_input")
    if isinstance(tin, dict) and "file_path" not in tin and "path" in tin:
        payload = dict(payload)
        payload["tool_input"] = {**tin, "file_path": tin["path"]}
    return payload


def _kimi_first_prompt_block(root: Optional[Path], payload: dict) -> str:
    """Session-start content for Kimi, delivered on the FIRST prompt of each
    session: Kimi's SessionStart hook is observation-only (stdout never
    reaches the context), so the worklog + memory micro-index ride the first
    UserPromptSubmit instead. Fires exactly once per session_id — and never
    without one, or every prompt would carry the greeting."""
    session_id = str(payload.get("session_id") or "")
    if not session_id:
        return ""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return ""
    try:
        if memory.greeted(conn, session_id):
            return ""
        block = "\n".join(p for p in (worklog_index(root, payload, client="kimi"),
                                      session_index(root, payload, client="kimi")) if p)
        memory.mark_greeted(conn, session_id)
        return block
    finally:
        conn.close()


_SUBAGENT_GOAL_CHARS = 200
_SUBAGENT_CONVENTIONS = 6
_SUBAGENT_FAILURES = 2


def subagent_index(root: Optional[Path], payload: dict) -> str:
    """Compact context for a freshly spawned subagent (SubagentStart).

    Subagents start with an empty context and never see the parent session's
    SessionStart or UserPromptSubmit injections. They get the current handoff
    goal plus active `convention` and `failure` entries, and never advance
    `session_watermark` so the parent session's delta stays intact.

    A convention is a rule to follow, and a subagent may have no MCP tools to
    resolve a pointer with, so one that costs at most half the budget goes in
    whole; everything else stays a pointer. The top failures always get their
    pointer lines.
    """
    cfg = load_config(root)
    if not cfg["session_start"].get("enabled", True):
        return ""
    try:
        conn = _connect(root)
    except FileNotFoundError:
        return ""
    try:
        st = memory.stats(conn)
        ho = worklog.get_handoff(conn)
        goal = (ho["goal"] or "").strip() if ho else ""
        if not st["total"] and not goal:
            return ""
        budget = int(cfg["session_start"].get("subagent_budget_tokens", 600))
        lines = [f"<memguard>Subagent context ({st['total']} project memories; "
                 "query with `memory_query` before assuming):"]
        if goal:
            goal = " ".join(goal.split())
            if len(goal) > _SUBAGENT_GOAL_CHARS:
                goal = goal[:_SUBAGENT_GOAL_CHARS].rsplit(" ", 1)[0] + "..."
            lines.append(f"Goal: {goal}")
        used = sum(count_tokens(ln) for ln in lines)
        def _top(kind: str, limit: int) -> list[dict]:
            found = conn.execute(
                f"SELECT id, type, content, intent, tainted FROM memories "
                f"WHERE {memory._ACTIVE} AND type = ? "
                "ORDER BY access_count DESC, id DESC LIMIT ?", (kind, limit)).fetchall()
            return [{**dict(r), "scope": "project"} for r in found]

        # failures are sized first so that conventions, however many fit
        # whole, cannot crowd every dead end out of the block
        failures = []
        for row in _top("failure", _SUBAGENT_FAILURES):
            line = _recall_line(row, "pointer")
            t = count_tokens(line)
            if used + t <= budget:
                failures.append(line)
                used += t
        for row in _top("convention", _SUBAGENT_CONVENTIONS):
            line = _recall_line(row, "full")
            if count_tokens(line) > min(budget // 2, budget - used):
                line = _recall_line(row, "pointer")
            t = count_tokens(line)
            if used + t > budget:
                continue
            lines.append(line)
            used += t
        lines.extend(failures)
        lines.append("</memguard>")
        return "\n".join(lines)
    finally:
        conn.close()


def handle_hook(event: str, payload: dict,
                client: Optional[str] = None) -> tuple[int, str, str]:
    """Pure dispatcher: returns (exit_code, stdout, stderr). Fail-open."""
    try:
        payload = _normalize_payload(payload)
        root = _root_for(payload)
        _record_heartbeat(root, event, client)
        if event == "pre-tool-use":
            cfg = load_config(root)
            allow_self = bool(cfg["rules"].get("allow_self_edit", False))
            reason = rules.check_pre_tool_use(rules.load_rules(root), payload, root=root,
                                              allow_self_edit=allow_self)
            if reason:
                _record_rule_fires(root, [reason], "block")
                streak = _record_action(root, payload, "block", reason, cfg)
                cb = int((cfg.get("evidence") or {}).get("circuit_breaker_threshold", 3))
                msg = f"MemGuard blocked this: {reason}"
                if cb > 0 and streak >= cb:
                    _record_fired_ids(root, [rules.CIRCUIT_BREAKER_RULE_ID], "block")
                    msg += (f"\n[CIRCUIT BREAKER] Blocked {streak} times on this "
                            "target - stop retrying the same call, check memory_query or "
                            "ask the user.")
                return (2, "", msg)
            try:
                gate = failure_gate(root, payload)
            except Exception:  # noqa: BLE001 - a memory lookup must not block an edit
                gate = ""
            if gate:
                _record_action(root, payload, "gate", None, cfg)
                return (2, "", gate)
            _record_action(root, payload, "allow", None, cfg)
            return (0, "", "")
        if event == "post-tool-use":
            if (payload.get("tool_name") or "") not in rules.EDIT_TOOLS:
                _track_taint(root, payload)
                return (0, "", "")
            notes = rules.run_post_tool_use(rules.load_rules(root), payload)
            if notes:
                _record_rule_fires(root, notes, "after_edit")
            block = anchor_block(root, payload)
            parts = [*notes, block] if block else notes
            if parts:
                # exit 2 is the only PostToolUse channel whose text reaches the
                # model — stdout on exit 0 lands in the transcript the agent
                # never sees. That applied to the after-edit notes too: a
                # formatter that failed on the file just written was reported
                # to nobody. The tool has already run, so this warns, never
                # blocks; notes are only produced when something went wrong.
                return (2, "", "\n".join(parts))
            return (0, "", "")
        if event == "stop":
            reason = rules.check_stop(rules.load_rules(root), payload)
            if reason:
                _record_rule_fires(root, [reason], "before_stop")
                return (2, "", f"MemGuard: {reason}")
            claimed = verify.unbacked_claims(payload, load_config(root))
            if claimed:
                _record_fired_ids(root, verify.rule_ids_for(claimed), verify.RULE_KIND)
                return (2, "", f"MemGuard: {verify.note_for(claimed)}")
            return (0, "", "")
        if event == "session-start":
            _roi_autoscan(root)
            _share_autoimport(root)
            parts = [worklog_index(root, payload, client=client),
                     session_index(root, payload, client=client)]
            return (0, "\n".join(p for p in parts if p), "")
        if event == "subagent-start":
            block = subagent_index(root, payload)
            if not block:
                return (0, "", "")
            # Unlike SessionStart/UserPromptSubmit, plain stdout from this event
            # never reaches the model - only `additionalContext` does.
            return (0, json.dumps({"hookSpecificOutput": {
                "hookEventName": "SubagentStart",
                "additionalContext": block}}, ensure_ascii=False), "")
        if event == "user-prompt-submit":
            parts = [_kimi_first_prompt_block(root, payload) if client == "kimi" else "",
                     recall_block(root, payload), clear_nudge(root, payload)]
            return (0, "\n".join(p for p in parts if p), "")
        if event == "pre-compact":
            return (0, "", pre_compact(root, payload))
        return (0, "", f"[memguard] unknown hook event '{event}'")
    except Exception as exc:  # noqa: BLE0001 - a hook must never brick the session
        return (0, "", f"[memguard] hook error (fail-open): {exc}")


def run_hook(event: str, client: Optional[str] = None) -> int:
    """One hook call end to end: payload from stdin, verdict on stdout/stderr.
    Returns the exit code."""
    force_utf8_stdio()
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    code, out, err = handle_hook(event, payload, client=client)
    if out:
        sys.stdout.write(out + "\n")
    if err:
        sys.stderr.write(err + "\n")
    return code


def fast_args(argv: list[str]) -> Optional[tuple[str, Optional[str]]]:
    """(event, client) when *argv* - what follows `memguard hook` - is a plain
    hook call; None for anything else (`--help`, a typo), which is left to the
    click command so its messages stay in one place."""
    event = client = None
    it = iter(argv)
    for arg in it:
        if arg == "--client":
            client = next(it, None)
            if client is None:
                return None
        elif arg.startswith("--client="):
            client = arg.split("=", 1)[1]
        elif arg.startswith("-") or event is not None:
            return None
        else:
            event = arg
    return (event, client) if event in EVENTS else None
