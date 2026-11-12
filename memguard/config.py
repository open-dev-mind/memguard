"""Config (`.memguard/config.yaml`) with safe defaults + a tiny .env loader.

Missing file or missing keys never raise — callers always get a complete dict.
Invalid YAML doesn't raise either, but it warns on stderr: silently falling
back to defaults hides typos (e.g. a duplicated `model:` key) from the user.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Optional

import yaml

from memguard.db import DIR_NAME, find_root

CONFIG_NAME = "config.yaml"

DEFAULTS: dict[str, Any] = {
    "embedding": {
        # auto = nvidia when NVIDIA_API_KEY is set, otherwise none (FTS-only).
        "provider": "auto",            # auto | nvidia | local | none
        "model": "nvidia/nemotron-3.5-embed-8b",
        "dim": 4096,
        "local_model": "all-MiniLM-L6-v2",
    },
    "recall": {
        # UserPromptSubmit hook: automatic memory recall. Everything injected
        # here is resent with every later prompt of the session, so precision
        # beats coverage: vector mode injects only above min_score (silence
        # otherwise), pointer style injects one-liners instead of full text,
        # and dedup never injects the same memory twice into one session.
        "enabled": True,
        "mode": "auto",         # auto = vector when embeddings available, else fts
        "min_score": 0.45,      # vector mode: cosine gate, calibrated for
                                # nemotron-3.5-embed-8b; tune per project with
                                # `memguard bench <probe> --calibrate`
        "style": "pointer",     # pointer = id + snippet (fetch via memory_query) | full
        "dedup": True,          # skip memories already injected this session
        "budget_tokens": 500,
        "limit": 3,
        "min_prompt_chars": 12,
        "skip_confirmations": True,  # WP7/K2: also skip pure "ok/tak/kontynuuj"
                                     # prompts up to skip_max_chars, not just
                                     # ones under min_prompt_chars
        "skip_max_chars": 40,
        "redundancy_threshold": 0.6,  # WP7/K3: word-Jaccard above this between
                                      # two kept hits means "same fact" - drop
                                      # the second rather than spend budget on it
        "rerank": {
            # WP7/K5: widen the cosine candidate pool and let a reranker pick
            # the true top *limit* from it, but only when cosine's own top hit
            # is weak enough to be untrustworthy (score < min_score + margin) -
            # a clearly-strong top hit skips the extra API round-trip entirely.
            "enabled": True,
            "model": "nvidia/nemotron-3.5-rerank-8b",
            "pool": 10,       # cosine candidates considered before reranking
            "margin": 0.15,   # "uncertain zone" width above min_score
            "timeout_s": 3,
        },
    },
    "anchor_recall": {
        # PostToolUse hook: after an edit, surface the memories anchored to
        # that file. Per-prompt recall only fires when the *prompt* happens to
        # resemble the memory; this channel fires on the code being touched,
        # so a known pitfall reaches the agent even though nobody thought to
        # search for it. Deduped per session like recall, so a file edited ten
        # times costs the tokens once.
        "enabled": True,
        "budget_tokens": 300,
        "limit": 2,
        # PreToolUse: a `failure` memory anchored to the file refuses the
        # first edit of it per session, so the dead end is read before the
        # change exists rather than after.
        "pre_edit_failures": True,
    },
    "session_start": {
        # SessionStart hook: micro-index instead of injecting everything.
        "enabled": True,
        "budget_tokens": 250,
        "subagent_budget_tokens": 600,  # SubagentStart block, paid per spawn
        "top": 5,
        "delta": True,  # WP7/K1: after the first session per client, only
                        # inject what changed (new memories, a worklog whose
                        # text actually differs) instead of the full state
    },
    "context": {"default_budget": 1500},
    "consult": {
        # Panel consultation: the main (expensive) model frames the question
        # and synthesizes; the `consult` tool fans it out to this panel.
        # Entries are "provider/model-id" — paid models are a human decision
        # made here, never picked by the agent. Defaults are free NIM models.
        "enabled": True,
        "panel": ["nvidia/nvidia/nemotron-3-ultra-550b-a55b",
                  "nvidia/minimaxai/minimax-m3.1-flash",
                  "nvidia/meta/muse-glimmer-30b"],
        "system": None,                # override the built-in system prompt
        "temperature": 0.4,
        "max_tokens": 4000,
        "timeout_s": 480,              # reasoning models can think for minutes
        "models_ttl_h": 24,            # cache lifetime of the model catalog
    },
    "roi": {
        # WP6 stage 2: offline transcript mining — was an injected memory ever
        # used? Feeds `memguard roi` / `report` and a recall score penalty.
        "enabled": True,
        "auto_scan": True,      # incremental scan at session start (fail-open)
        "max_files": 20,        # newest transcripts considered per scan
        "penalty": 0.05,        # zero-ROI memories must clear min_score+penalty
        "min_injections": 3,    # don't judge a memory before this many injections
    },
    "contrast": {
        # `memguard contrast`: replay recalled memories against the prompts
        # they were recalled for, with and without them. Manual command only.
        # Generator and judge must be different model families, or the judge
        # grades its own phrasing. Free NIM models; paid ones are your call.
        "generator": "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
        "judge": "nvidia/minimaxai/minimax-m3.1-flash",
        "temperature": 0.7,
        "max_tokens": 1500,
        "timeout_s": 120,
        "concurrency": 2,       # free NIM answers 429 above this
        "retries": 6,
    },
    "nudge": {
        # When the session transcript grows past the threshold, inject a
        # one-line reminder (once per session): update the handoff and suggest
        # /clear — the cheapest lever against context cost.
        "enabled": True,
        "transcript_mb": 5.0,
    },
    "precompact": {
        # WP6 stage 3: snapshot work state into the handoff right before
        # context compaction (never overwrites a handoff updated this session).
        "enabled": True,
    },
    "rules": {
        # Built-in guard (not a YAML rule): the agent may not edit
        # rules.yaml/config.yaml, or it could disable the rule layer itself.
        "allow_self_edit": False,
    },
    "verify": {
        # Experimental Stop-hook (Claude only): warn when a reply claims a
        # memory/handoff/question action whose tool never ran this turn.
        "enabled": False,
    },
    "evidence": {
        # Log every guarded tool call (allowed too), not just rule firings.
        # On by default: the cost is one insert per pre-tool-use hook (12 ms
        # measured against a 466 ms hook call), and a trail that is off by
        # default records nothing on the day you need to ask what happened.
        "enabled": True,
        "detail_chars": 200,   # truncate the logged path/command to this
        "retention_days": 30,  # `memguard gc` prunes older rows; 0 = keep all
        "circuit_breaker_threshold": 3,  # consecutive blocks on same target; 0 = off
    },
    "hygiene": {
        # Replace credentials in a memory before it is written.
        "redact_secrets": True,
        # Label memories saved in a session that had read external content
        # (web, other MCP servers); `memguard annotate N --trust` clears it.
        "taint": True,
    },
    "share": {
        # Team memory through git: `memguard export` writes
        # .memguard/shared.jsonl; SessionStart imports it when it changed.
        "auto_import": True,
    },
    "capture": {
        # Passive extraction (`memguard review --scan`): a safety net for an
        # agent that never calls memory_add. Off by default (consult #58
        # backlog item 3 audit, 2026-07-24): on this project's own queue, 12
        # candidates over 5 days, 0 accepted, 12 rejected — an agent that
        # already saves decisions via memory_add (the documented convention)
        # makes this queue pure redundant review overhead, not a safety net.
        "enabled": False,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def load_config(start: Optional[Path] = None) -> dict[str, Any]:
    """Merged config: DEFAULTS overlaid with the nearest `.memguard/config.yaml`."""
    root = find_root(start)
    if root is None:
        return _deep_merge(DEFAULTS, {})
    path = root / DIR_NAME / CONFIG_NAME
    if not path.exists():
        return _deep_merge(DEFAULTS, {})
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        _warn_ignored(path, exc)
        loaded = {}
    if not isinstance(loaded, dict):
        _warn_ignored(path, "top level is not a mapping")
        loaded = {}
    return _deep_merge(DEFAULTS, loaded)


def _warn_ignored(path: Path, problem: object) -> None:
    # ASCII only: Windows consoles often run a legacy codepage on stderr
    print(f"[memguard] ignoring {path} ({' '.join(str(problem).split())}) - using defaults",
          file=sys.stderr)


def load_dotenv(start: Optional[Path] = None) -> Optional[Path]:
    """Load the nearest `.env` (walking up) into os.environ without overriding
    variables already set in the real environment. Returns the path or None."""
    start = (start or Path.cwd()).resolve()
    for parent in [start, *start.parents]:
        env_path = parent / ".env"
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                val = val.strip()
                # dotenv-style quoting: a quoted value is taken verbatim
                # (no inline-comment split — '#' may be part of a secret)
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
                    val = val[1:-1]
                else:
                    val = val.split("#", 1)[0].strip()
                os.environ.setdefault(key.strip(), val)
            return env_path
    return None
