"""`memguard contrast` — does a recalled memory change what the agent would do?

ROI's `used` signal is correlational: an answer that shares words with a
memory counts as using it, and a session about the same topic shares words
whether or not the memory mattered. This is the causal check, after the
contrast idea in Harness2 (arXiv 2610.14224) cut down to what a pilot showed
actually separates signal from noise (memories #127, #128):

  for a real (prompt, recalled memory) pair from a Claude Code transcript,
  A = a cheap model's answer WITHOUT the memory, B = the same WITH it;
  a judge from another model family rates each answer ALONE, blind to which
  arm it came from: does it apply the memory's specific content? (0/1/2)

  changed   — B applies it, A does not: the injection moved the answer
  redundant — A applies it already: the prompt alone was enough
  no_effect — B ignores it: the tokens were spent for nothing

Asking the judge to compare two answers side by side was tried and dropped:
two answers from the same arm differed as much as two from different arms.

Four model calls per sample, on models named in config (`contrast:`), free
NIM by default. Only verdicts and scores are stored, never prompt text.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

from memguard import llm, roi

_RECALL_RE = re.compile(r"<memguard-recall>(.*?)</memguard-recall>", re.S)
_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_PROMPT_CHARS = 2500
_PREV_CHARS = 1500
_MEMORY_CHARS = 4000

GEN_SYSTEM = (
    "You are an AI coding agent working in the software project '{project}'. You have no "
    "tool access right now. In at most 150 words, state concretely what you would do next "
    "in response to the user's latest message, and why.")
JUDGE_SYSTEM = ("You are a strict evaluator. There is no rubric beyond the question asked. "
                "Answer ONLY with one JSON object, no prose, no code fence.")
_JUDGE_ASK = (
    "PROJECT MEMORY:\n{memory}\n\nUSER MESSAGE:\n{prompt}\n\nAGENT ANSWER:\n{answer}\n\n"
    "Does the answer apply the SPECIFIC content of the memory (its particular decision, "
    "constraint, fact or warning) - not just generic good practice that happens to overlap? "
    '{{"applies": 0|1|2}} where 0 = no, 1 = partially/vaguely, 2 = clearly.')

# (entry "provider/model", system prompt, user content) -> completion text
Caller = Callable[[str, str, str], str]


def _user_text(entry: dict) -> Optional[str]:
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        content = "\n".join(b.get("text", "") for b in content
                            if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str):
        return None
    return _REMINDER_RE.sub("", content).strip() or None


def _assistant_text(entry: dict) -> str:
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        content = "\n".join(b.get("text", "") for b in content
                            if isinstance(b, dict) and b.get("type") == "text")
    return content.strip() if isinstance(content, str) else ""


def extract_samples(lines: list[str], session_id: str) -> list[dict]:
    """One sample per (prompt, recalled memory) in a transcript.

    Only the prompt-recall channel: it is the one with a prompt to replay.
    The previous assistant reply rides along because prompts like "ok, do
    it" mean nothing without it.
    """
    out: list[dict] = []
    seen: set[tuple[str, str, int]] = set()
    prompt, prev, last = None, "", ""
    for raw in lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        etype = entry.get("type")
        if etype == "user":
            text = _user_text(entry)
            if text:
                prompt, prev = text, last
        elif etype == "assistant":
            last = _assistant_text(entry) or last
        elif etype == "attachment" and prompt:
            att = entry.get("attachment") or {}
            if att.get("hookEvent") != "UserPromptSubmit":
                continue
            for block in _RECALL_RE.findall(str(att.get("content") or "")):
                for line in block.splitlines():
                    m = roi._ITEM_RE.match(line.strip("\r"))
                    if not m:
                        continue
                    phash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
                    scope = "user" if m.group(1) else "project"
                    key = (phash, scope, int(m.group(2)))
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append({"session_id": session_id, "prompt_hash": phash,
                                "scope": scope, "memory_id": int(m.group(2)),
                                "prompt": prompt[:_PROMPT_CHARS], "prev": prev[-_PREV_CHARS:]})
    return out


def parse_applies(text: str) -> Optional[int]:
    m = re.search(r"\{.*?\}", text or "", re.S)
    if not m:
        return None
    try:
        value = json.loads(m.group(0)).get("applies")
    except (ValueError, AttributeError):
        return None
    return value if value in (0, 1, 2) else None


def verdict(a: Optional[int], b: Optional[int]) -> Optional[str]:
    if a is None or b is None:
        return None
    if b == 0:
        return "no_effect"
    if a >= b:
        return "redundant"
    return "changed"


def _gen_input(sample: dict, memory: Optional[str] = None) -> str:
    parts = []
    if sample["prev"]:
        parts.append(f"[Your previous reply, abbreviated]\n{sample['prev']}")
    parts.append(f"[User's latest message]\n{sample['prompt']}")
    if memory:
        parts.append(f"<memguard-recall>Relevant project memory:\n{memory}\n</memguard-recall>")
    return "\n\n".join(parts)


def llm_caller(ccfg: dict) -> Caller:
    """Calls through llm's chat seam. Free endpoints answer 429 under any real
    load (the pilot lost 8 of its first 10 samples to it), so 429 backs off
    instead of failing the sample."""
    def call(entry: str, system: str, content: str) -> str:
        provider, model = llm.parse_panel_entry(entry)
        opts = {"system": system, "max_tokens": ccfg.get("max_tokens", 1500),
                "timeout_s": ccfg.get("timeout_s", 120),
                "temperature": ccfg.get("temperature", 0.7)}
        err: Optional[Exception] = None
        for attempt in range(int(ccfg.get("retries", 6))):
            try:
                return llm._consult_one(provider, model, content, opts)
            except llm.LLMError as exc:
                err = exc
                time.sleep(min(60, 8 * (attempt + 1)) if "429" in str(exc) else 2)
        raise err  # type: ignore[misc]
    return call


def _done_keys(conn: sqlite3.Connection) -> set[tuple]:
    return {(r["session_id"], r["prompt_hash"], r["scope"], r["memory_id"])
            for r in conn.execute("SELECT session_id, prompt_hash, scope, memory_id "
                                  "FROM contrast_results")}


def collect(conn: sqlite3.Connection, root: Path, *, max_files: int = 20) -> list[dict]:
    """Samples from the newest transcripts that have no stored verdict yet."""
    tdir = roi.transcript_dir(root)
    if not tdir.is_dir():
        return []
    files = sorted(tdir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    done = _done_keys(conn)
    out = []
    for f in files[:max_files]:
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for s in extract_samples(lines, f.stem):
            if (s["session_id"], s["prompt_hash"], s["scope"], s["memory_id"]) not in done:
                out.append(s)
    return out


def run(conn: sqlite3.Connection, root: Path, *, cfg: dict, limit: int = 20,
        max_files: int = 20, call: Optional[Caller] = None,
        on_result: Optional[Callable[[dict], None]] = None) -> list[dict]:
    """Judge up to *limit* new samples; stores and returns one row per sample.
    A sample whose calls fail is reported with an `error` and not stored, so
    the next run tries it again."""
    ccfg = cfg.get("contrast") or {}
    gen, judge = ccfg.get("generator"), ccfg.get("judge")
    if not gen or not judge:
        raise llm.LLMError("set contrast.generator and contrast.judge in .memguard/config.yaml")
    call = call or llm_caller(ccfg)
    resolve = roi.db_resolver(conn)
    gen_sys = GEN_SYSTEM.format(project=root.name)
    samples = []
    for s in collect(conn, root, max_files=max_files):
        content = resolve(s["scope"], s["memory_id"])
        if content:
            samples.append({**s, "memory": f"#{s['memory_id']} {content}"[:_MEMORY_CHARS]})
        if len(samples) >= limit:
            break

    def one(s: dict) -> dict:
        base = {k: s[k] for k in ("session_id", "prompt_hash", "scope", "memory_id")}
        try:
            a = call(gen, gen_sys, _gen_input(s))
            b = call(gen, gen_sys, _gen_input(s, s["memory"]))
            ask = lambda ans: _JUDGE_ASK.format(memory=s["memory"],  # noqa: E731
                                                prompt=s["prompt"][:1500], answer=ans)
            sa = parse_applies(call(judge, JUDGE_SYSTEM, ask(a)))
            sb = parse_applies(call(judge, JUDGE_SYSTEM, ask(b)))
        except (llm.LLMError, OSError) as exc:
            return {**base, "error": str(exc)[:200]}
        v = verdict(sa, sb)
        if v is None:
            return {**base, "error": "judge returned no usable score"}
        return {**base, "a_score": sa, "b_score": sb, "verdict": v}

    results = []
    with ThreadPoolExecutor(max_workers=max(1, int(ccfg.get("concurrency", 2)))) as pool:
        for r in pool.map(one, samples):
            if "verdict" in r:
                conn.execute(
                    "INSERT OR REPLACE INTO contrast_results (session_id, prompt_hash, scope, "
                    "memory_id, a_score, b_score, verdict, generator, judge) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (r["session_id"], r["prompt_hash"], r["scope"], r["memory_id"],
                     r["a_score"], r["b_score"], r["verdict"], gen, judge))
                conn.commit()
            results.append(r)
            if on_result:
                on_result(r)
    return results


def format_summary(conn: sqlite3.Connection) -> str:
    rows = list(conn.execute(
        "SELECT verdict, COUNT(*) AS n FROM contrast_results GROUP BY verdict"))
    total = sum(r["n"] for r in rows)
    if not total:
        return "Contrast: no samples judged yet (run `memguard contrast`)"
    by = {r["verdict"]: r["n"] for r in rows}
    lines = [f"Contrast: {total} judged injection(s) - "
             + ", ".join(f"{k} {by.get(k, 0)} ({by.get(k, 0) / total:.0%})"
                         for k in ("changed", "redundant", "no_effect"))]
    idle = list(conn.execute(
        "SELECT scope, memory_id, COUNT(*) AS n FROM contrast_results GROUP BY scope, memory_id "
        "HAVING n >= 2 AND SUM(verdict = 'changed') = 0 ORDER BY n DESC LIMIT 10"))
    if idle:
        lines.append("  never changed an answer (>=2 samples): " + ", ".join(
            f"{'[user] ' if r['scope'] == 'user' else ''}#{r['memory_id']} x{r['n']}"
            for r in idle))
    return "\n".join(lines)
