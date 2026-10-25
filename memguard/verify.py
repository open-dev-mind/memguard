"""Claim verification (WP4, experimental, Claude-only).

Agents confabulate: they end a turn saying "I saved that to memory" or "handoff
updated" without ever calling the tool. A markdown rule can't catch that — but a
Stop hook can. It reads the current turn from the transcript, and if the final
message *claims* an action whose tool never ran this turn, it blocks once with a
warning so the agent either does it or corrects the message.

Deliberately conservative and opt-in (`verify.enabled`, default off): a false
positive costs the user an extra turn, so claims are matched only in clear past
tense, and the check fires at most once (guarded by stop_hook_active).

Only Claude Code has Stop hooks, so this runs there only — but it validates the
approach against the confabulations first seen from other CLIs.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

# Firings are logged under `kind` so the report can tell them apart from
# rules.yaml rules, which are the only thing `rule_events` held before.
RULE_KIND = "verify"

# One category per (claim in prose) -> (tool that would make it true). A claim
# with no matching tool call this turn is a mismatch. `rule_id` is the stable
# name of that category in the firing log — prose keys read well in the warning
# but would silently re-bucket every past firing if the wording ever changed.
_CATEGORIES = {
    "a memory": {
        "rule_id": "verify:memory",
        # the (?!\.[A-Za-z]) lookahead keeps filenames like memory.py from
        # reading as a claim ("added a helper in memory.py" is not a save)
        "claim": re.compile(
            r"\b(saved|stored|recorded|added)\b[^.]{0,40}\bmemor(?:y|ies)\b(?!\.[A-Za-z])|"
            r"\bmemory_add\b|"
            r"zapisa\w*[^.]{0,40}pami|do pami\w+ci",
            re.IGNORECASE),
        "tool_suffix": "memory_add",
        "bash": re.compile(r"memguard\s+add\b"),
    },
    "the handoff": {
        "rule_id": "verify:handoff",
        "claim": re.compile(
            r"\b(updated|set|saved|wrote)\b[^.]{0,25}\bhandoff\b|"
            r"\bhandoff\b[^.]{0,25}\b(updated|saved|set)\b|"
            r"\bhandoff_set\b|zaktualizowa\w*[^.]{0,20}handoff",
            re.IGNORECASE),
        "tool_suffix": ("handoff_set", "handoff"),
        "bash": re.compile(r"memguard\s+handoff\b"),
    },
    "an open question": {
        "rule_id": "verify:question",
        "claim": re.compile(
            r"\b(opened|added|logged|recorded)\b[^.]{0,30}\bquestion|"
            r"\bquestion_add\b|otwar\w*[^.]{0,20}pytani",
            re.IGNORECASE),
        "tool_suffix": ("question_add", "questions"),
        "bash": re.compile(r"memguard\s+questions\s+add\b"),
    },
}


# Quoted and backticked text is *mentioned*, not claimed. The first firing this
# check ever produced (2026-08-13, minutes after it was armed) was its own regex
# tripping over a reply that quoted the sentence it catches — and a repo whose
# subject is this mechanism discusses it constantly, so the meta-conversation
# would have dominated the corpus. Stripping the spans costs no detection: in
# ordinary phrasing the verb and the object sit outside the quotes (saved the
# note about "X" to memory still matches).
# Each alternative is single-line and needs its closing mark, so one stray quote
# blanks nothing instead of eating the rest of the reply.
# A typographic opener closed by a straight quote is not a typo but the common
# case in Polish prose, and the firing that prompted this was exactly that shape
# — so the closer is either mark, not the matching one.
_QUOTED = re.compile(
    r"[„“][^„“”\"\n]*[”\"]"
    r"|\"[^\"\n]*\""
    r"|`[^`\n]*`")


def _spoken(text: str) -> str:
    """*text* with quoted spans and code spans blanked, so only what the reply
    actually asserts is matched. Blanked, not deleted — removing them outright
    would fuse the words on either side into a claim neither of them made."""
    return _QUOTED.sub(" ", text)


# A claim under negation reports that something did NOT happen. Real false
# positive 2026-10-25 (#133): "Nic z niej nie trafiło do pamięci" matched
# `do pamięci` and blocked the turn. Negation scopes over its own clause only,
# so "Zapisałem do pamięci, ale nie zmieniłem kodu" is still a claim — a
# reply-wide scope would make any "not" anywhere a blanket exemption.
_NEGATION = re.compile(r"\b(?:nie|nic|żadn\w*|ani|not|no|never|nothing|none)\b|n't\b",
                       re.IGNORECASE)
_CLAUSE_BREAKS = ".!?;:,\n"


def _asserts(claim: re.Pattern, text: str) -> bool:
    """Whether *claim* matches somewhere outside a negated clause."""
    for m in claim.finditer(text):
        head = text[:m.start()]
        start = max(head.rfind(c) for c in _CLAUSE_BREAKS) + 1
        if not _NEGATION.search(head[start:] + m.group(0)):
            return True
    return False


def _is_user_prompt(entry: dict) -> bool:
    """A real user turn, not a tool_result carried on a user-role message."""
    if entry.get("type") != "user":
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result"
                       for b in content)
    return False


def _last_turn(transcript_path: str) -> Optional[tuple[str, list[dict]]]:
    """(assistant text, tool_use blocks) since the last user prompt, or None."""
    path = Path(transcript_path)
    if not path.exists():
        return None
    entries: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    start = 0
    for i, e in enumerate(entries):
        if _is_user_prompt(e):
            start = i + 1
    text_parts: list[str] = []
    tools: list[dict] = []
    for e in entries[start:]:
        msg = e.get("message") or {}
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text_parts.append(block.get("text") or "")
            elif block.get("type") == "tool_use":
                tools.append(block)
    return "\n".join(text_parts), tools


def _tool_ran(tools: list[dict], suffix, bash_rx: re.Pattern) -> bool:
    """*suffix* is a str or tuple of str — the 0.7.0 tool merge renamed
    handoff_set/question_add, and old transcripts still carry old names."""
    for t in tools:
        name = t.get("name") or ""
        if name.endswith(suffix):
            return True
        if name == "Bash" and bash_rx.search(str((t.get("input") or {}).get("command", ""))):
            return True
    return False


def unbacked_claims(payload: dict, cfg: dict) -> list[str]:
    """Category names the final message claims without a backing tool call."""
    if not (cfg.get("verify") or {}).get("enabled", False):
        return []
    if payload.get("stop_hook_active"):
        return []  # we already nudged once this turn — never loop
    transcript = payload.get("transcript_path")
    if not transcript:
        return []
    try:
        turn = _last_turn(transcript)
    except OSError:
        return []
    if turn is None:
        return []
    text, tools = turn
    if not text.strip():
        return []
    asserted = _spoken(text)
    return [
        name for name, spec in _CATEGORIES.items()
        if _asserts(spec["claim"], asserted)
        and not _tool_ran(tools, spec["tool_suffix"], spec["bash"])
    ]


def rule_ids_for(names: list[str]) -> list[str]:
    """Firing-log ids for the categories *names*, for `memguard report`."""
    return [_CATEGORIES[n]["rule_id"] for n in names if n in _CATEGORIES]


def note_for(names: list[str]) -> str:
    claims = ", ".join(names)
    return (f"your reply says you updated {claims}, but no matching tool call "
            f"ran this turn. Either make the call now (memory_add / handoff / "
            f"questions) or correct the reply so it does not claim it.")


def verify_claims(payload: dict, cfg: dict) -> Optional[str]:
    """Warning text when the final message claims an action the turn never took."""
    names = unbacked_claims(payload, cfg)
    return note_for(names) if names else None
