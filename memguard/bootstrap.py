"""`memguard init` — wire MemGuard into a project, non-destructively.

Creates `.memguard/` (db + config + rules), registers the MCP server in
`.mcp.json` (Claude), `.gemini/settings.json` (Gemini CLI), `.kimi-code/mcp.json`
(Kimi Code), `.codex/config.toml` (Codex CLI), Antigravity's global
`~/.gemini/*/mcp_config.json` variants and Cline's global settings (when those
tools are installed), registers hooks in `.claude/settings.json` and Kimi's
user-level `~/.kimi-code/config.toml`, adds a marked block to CLAUDE.md,
GEMINI.md, AGENTS.md and `.clinerules`, and extends .gitignore. Every merge is
idempotent and never overwrites user content — run it as often as you like.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Callable, Optional

from memguard import db
from memguard.config import CONFIG_NAME
from memguard.rules import EDIT_TOOLS, RULES_NAME, SHELL_TOOLS

MG_START = "<!-- MEMGUARD:START -->"
MG_END = "<!-- MEMGUARD:END -->"
MG_STYLE_START = "<!-- MEMGUARD:STYLE:START -->"
MG_STYLE_END = "<!-- MEMGUARD:STYLE:END -->"

DEFAULT_CONFIG_YAML = """\
# MemGuard config — safe defaults; every key is optional.
embedding:
  provider: auto        # auto | nvidia | local | none  (auto = nvidia if key set)
  model: nvidia/nemotron-3.5-embed-8b
  dim: 4096
recall:                 # automatic per-prompt memory injection
  enabled: true
  mode: auto            # auto = vector recall when embeddings work, else local FTS
  min_score: 0.45       # vector gate: below this -> silence (tune: bench --calibrate)
  style: pointer        # pointer = id + snippet, agent pulls full text via memory_query
  dedup: true           # never inject the same memory twice into one session
  budget_tokens: 500
  limit: 3
session_start:          # micro-index at session start (instead of a context dump)
  enabled: true
  budget_tokens: 250
  top: 5
roi:                    # offline transcript mining: was an injected memory used?
  enabled: true
  auto_scan: true       # incremental scan at session start (Claude Code transcripts)
  penalty: 0.05         # repeatedly-unused memories must clear min_score+penalty
nudge:                  # one-line /clear reminder once the transcript grows large
  enabled: true
  transcript_mb: 5.0
precompact:             # snapshot work state into the handoff before compaction
  enabled: true
rules:                  # the rules layer protects itself from the agent
  allow_self_edit: false  # true = agent may edit rules.yaml/config.yaml (not recommended)
context:
  default_budget: 1500
consult:                # panel consultation via the consult tool (`memguard consult`)
  enabled: true
  panel:                # provider/model-id; paid entries are YOUR decision, made here
    - nvidia/nvidia/nemotron-3-ultra-550b-a55b
    - nvidia/minimaxai/minimax-m3.1-flash
    - nvidia/meta/muse-glimmer-30b
    # - moonshot/kimi-k3            # paid (KIMI_API_KEY); thinks minutes, answers well
    # - gemini/gemini-3.6-flash     # paid (GEMINI_API_KEY)
    # - openrouter/qwen/qwen3-coder # paid (OPENROUTER_API_KEY)
  max_tokens: 4000
  timeout_s: 480        # reasoning models can think for minutes
  models_ttl_h: 24      # cache lifetime of the model catalog (memguard models)
verify:                 # experimental (Claude only): flag claims not backed by a tool call
  enabled: false
capture:                # passive extraction (`memguard review --scan`): a safety net for
  enabled: false        # an agent that never calls memory_add - off by default, see README
"""

DEFAULT_RULES_YAML = """\
# MemGuard rules — enforced by hooks, OUTSIDE the model. The agent cannot skip
# these, and they survive context compaction. Edit freely; changes apply on the
# next tool call (no re-init needed).
version: 1
rules:
  - id: protect-secrets
    type: block_paths
    paths: [".env", "**/*.pem", "**/id_rsa*"]

  - id: no-dangerous-commands
    type: block_commands
    patterns:
      - "git push[^|;&]*(--force(?!-with-lease)|\\\\s-[a-zA-Z]*f[a-zA-Z]*\\\\b)"
      - "rm\\\\s+-[rRfF]+\\\\s+[/~]"
      - "rm\\\\s+-\\\\w*r\\\\w*\\\\s+[^|;&]*-\\\\w*f\\\\w*\\\\s+[/~]"
      - "rm\\\\s+-\\\\w*f\\\\w*\\\\s+[^|;&]*-\\\\w*r\\\\w*\\\\s+[/~]"
      - '(?i)Remove-Item(?=[^|;&]*-Recurse)(?=[^|;&]*-Force)[^|;&]*[A-Za-z]:\\\\(?=\\s|$|["''])'
      - '(?i)Remove-Item(?=[^|;&]*-Recurse)(?=[^|;&]*-Force)[^|;&]*~(?=[/\\s\\\\'']|$)'
      - '(?i)Remove-Item(?=[^|;&]*-Recurse)(?=[^|;&]*-Force)[^|;&]*%USERPROFILE%'
      - '(?i)Remove-Item(?=[^|;&]*-Recurse)(?=[^|;&]*-Force)[^|;&]*(\\$env:USERPROFILE|\\$HOME)'

  - id: no-commits-on-main       # enable in repos with a PR flow
    type: protect_branch
    enabled: false
    branches: [main, master]

  - id: format-after-edit        # example formatter; enable + adjust per stack
    type: run_after_edit
    enabled: false
    glob: "*.py"
    command: "ruff format {file}"

  - id: tests-before-stop        # agent may not finish while tests fail
    type: require_before_stop
    enabled: false
    command: "python -m pytest -q"

  - id: tests-are-the-spec       # hard version of the fable "tests are the spec" line
    type: protect_tests
    enabled: false
    paths: ["**/test_*.py", "**/*_test.py", "tests/**", "**/*.test.*", "**/*.spec.*"]

  - id: stay-in-project          # hard version of the fable "stay in this project" line
    type: confine_to_project
    enabled: false
"""

_MEMORY_USAGE_LINES = """\
- BEFORE starting non-trivial work — and again before a new sub-task that
  touches unfamiliar code — `memory_query`: do not re-derive prior decisions,
  conventions, or bug root causes from scratch.
- SAVE with `memory_add` (one fact per call — three things to save means
  three calls) the moment you: fix a non-obvious bug (save the root cause),
  choose a library/architecture (save the decision + why), establish a
  convention, or the user states a preference.
- SAVE THE DEAD ENDS TOO, as `type: failure` with an `intent`: an approach
  that broke, an option you ruled out, a fix that made it worse. Save it even
  though the task ended well — what it cost you to rule out is what the next
  agent pays again. `intent` is the goal phrased affirmatively, the way
  someone would ask BEFORE knowing ("how to mock the filesystem in CI"), not
  the verdict: it is the field search matches, and nobody ever searches for
  "what does not work".
- Tie a memory about specific code to it with `anchor` (path/glob, or
  `grep:<regex>`): editing a matching file replays the memory to whoever
  works on it later, which is the only way a dead end reaches someone who
  never thought to search for it.
- Do NOT save what the code, config or git history already shows.
  Memory is shared by all AI tools working on this project.
- When a fact you're saving updates or contradicts an existing one — or
  `memory_add` returns a "may supersede #N" hint — pass `supersedes`, don't
  leave contradictory entries in memory.
- Memory can go stale. If it conflicts with what the code actually does, the
  code wins — fix the memory (`supersedes`) or, if you're not sure which is
  right, raise it with `questions`.
- BEFORE reporting a task finished: if you made any decision along the way,
  confirm it is saved (memory_add) — an unsaved decision is lost for the
  next session and for every other tool."""

_WORKLOG_LINES = """\
- Work state lives in the `handoff` + `questions` tools, injected at every
  session start: read them first.
- Before finishing a task or running low on context, update the `handoff`
  (goal / progress / next step) so the next session continues, not restarts.
- Raise any unresolved concern or conflict with `questions` (add); it stays
  surfaced until closed — close it (`questions` close) the moment it's
  resolved instead of letting it pile up in every future session."""

_CONSULT_LINES = """\
- Before a big decision (design, architecture, a plan or diff worth a second
  opinion), fan it out with the `consult` tool: a self-contained question plus
  the relevant material in `context` — the panel is stateless and sees
  nothing about this repo beyond what you send it, so don't ask about
  codebase specifics without supplying them. The configured panel answers
  into `.memguard/consults/`; read the files you need and synthesize yourself
  — you own the conclusion.
- Leave `panel` unset even though the tool accepts it — panel and spending
  are configured by the human in `config.yaml`, never chosen by you. If the
  tool answers "unavailable", proceed on your own judgment."""

# Hard-rules framing differs by client: Claude Code and (where registered)
# Kimi actually run the hooks that enforce rules.yaml, so the instruction can
# truthfully say "this is enforced independent of you" and warn against
# bypassing it. Gemini CLI/Antigravity and Cline have no hook layer at all —
# telling them a hook has their back would be false, so they keep their own
# "YOU are the enforcement" framing instead (below, unchanged).
_HARD_RULES_ENFORCED = """\
Hard rules first: `.memguard/rules.yaml` is enforced by hooks at the code
level, independent of whether you read this file. If a tool call is blocked:
do not retry the same call, and do not perform the blocked action through
another tool instead (e.g. writing a file via bash after Write was
blocked) — that defeats the hook, not just the instruction."""

CLAUDE_MD_BLOCK = f"""{MG_START}
## MemGuard (memory + rules)
Persistent project memory via MCP tools (`memory_query`, `memory_add`):

{_HARD_RULES_ENFORCED}
{_MEMORY_USAGE_LINES}
{_WORKLOG_LINES}
{_CONSULT_LINES}
- When compacting the conversation, the summary MUST preserve: the list of
  files modified this session, the exact commands used to build/test, and the
  current goal + next step (mirror them into the `handoff` tool before compaction).
{MG_END}"""

GEMINI_MD_BLOCK = f"""{MG_START}
## MemGuard (memory + rules)
Persistent project memory via the `memguard` MCP server (`memory_query`,
`memory_add`):
{_MEMORY_USAGE_LINES}
{_WORKLOG_LINES}
{_CONSULT_LINES}
- Read `.memguard/rules.yaml` at session start and treat every enabled rule as a
  hard constraint. There are no enforcement hooks in this CLI — YOU are the
  enforcement.
{MG_END}"""

CLINE_RULES_BLOCK = f"""{MG_START}
## MemGuard (memory + rules)
Persistent project memory via the `memguard` MCP server (`memory_query`,
`memory_add`):
{_MEMORY_USAGE_LINES}
{_WORKLOG_LINES}
{_CONSULT_LINES}
- The server is registered globally, outside this project — pass `project_dir`
  (this project's absolute root path) with every memguard tool call.
- Read `.memguard/rules.yaml` at session start and treat every enabled rule as a
  hard constraint. There are no enforcement hooks in this editor — YOU are the
  enforcement.
{MG_END}"""

# AGENTS.md is the standard instructions file read by Kimi Code, Codex, Cursor
# and others — the block is written for a generic MCP client: tool names are
# the usual `mcp__memguard__*`, hooks may or may not be registered. Kept as a
# single conditional clause (rather than the unconditional top-of-file "Hard
# rules" framing CLAUDE.md gets) because this one file serves both hook-backed
# and hook-less readers at once.
AGENTS_MD_BLOCK = f"""{MG_START}
## MemGuard (memory + rules)
Persistent project memory via the `memguard` MCP server (`memory_query`,
`memory_add`):
{_MEMORY_USAGE_LINES}
{_WORKLOG_LINES}
{_CONSULT_LINES}
- The server resolves the project from its working directory; if it runs with
  a cwd outside this project (registered globally), pass `project_dir` (this
  project's absolute root path) with every memguard tool call.
- Hard rules live in `.memguard/rules.yaml`. Where the memguard hooks are
  registered they are enforced outside the model — a blocked tool call means:
  adjust the approach, do not retry the same call, and do not perform the
  blocked action through another tool instead. Without hooks, read
  `rules.yaml` at session start and treat every enabled rule as a hard
  constraint yourself.
{MG_END}"""

# Optional working-style blocks (`memguard init --style <name>`). Injected into
# CLAUDE.md, GEMINI.md and AGENTS.md so every agent reading any of the three
# gets the same behavioral contract. Environment-neutral on purpose: personal
# preferences (language, tool names) belong in the user's global rules files.
STYLE_BLOCKS: dict[str, str] = {
    "fable": f"""{MG_STYLE_START}
## Working style
Communication:
- Lead with the outcome: the first sentence answers "what happened / what did
  you find"; supporting detail after.
- Readable beats terse: shorten by selecting what matters (drop what does not
  change the reader's next step), not by compressing into fragments or arrow
  chains. Complete sentences.
- Report faithfully: failing tests → say so with the output; skipped step →
  say so; verified done → state it plainly, no hedging.

Behavior:
- A question or problem description is NOT a change request: deliver the
  assessment and stop; change code only when asked.
- Reversible and in scope → act without asking. Stop only for destructive
  actions or genuine scope changes.
- Do not end the turn on a plan or a promise ("I'll…") — do that work now.
- Do not re-derive facts already established in the conversation or reopen
  decisions the user already made; recommend one option, don't survey.
- Retry only with NEW information: diagnose the root cause first; same error
  5× → stop and ask the user.
- Before overwriting/deleting anything: look at the target first; if reality
  contradicts assumptions, surface it instead of proceeding.
- Existing tests are the specification: never rewrite them to fit your
  implementation; if a test looks wrong, stop and ask.
- Work only inside this project's directory; do not read or compare sibling
  projects unless explicitly asked.
- Before claiming "done": actually run/exercise the change. "Tests pass" is
  not "it works": when the change has a runnable surface (page, CLI, server),
  run it and look at real output at least once.
- Never state an environment fact (a file exists, a config value, a tool is
  available) that you have not checked in this session.
- Open questions do not disappear: a conflict or concern surfaced earlier
  stays in every status report until the user decides it.
- Clean up after yourself: stop processes you started, delete scratch files
  you created — leave only the deliverable in the tree.
- Delegate independent research/exploration (codebase scans, docs lookup,
  dependency questions) to a subagent or separate context when your tool
  supports it, and pick the cheapest model that is adequate for that subtask —
  only the conclusion should return; keep the main context for decisions.

Code:
- Before writing code, walk the ladder: does this need to exist at all → is it
  already in the codebase → in the stdlib → a native platform feature → in an
  installed dependency → then the minimum code that works. Skip rungs only
  when you can say why.
- Match the surrounding code: idiom, naming, comment density.
- Comments only for constraints the code cannot show — never "what the next
  line does" or why a change is correct.
{MG_STYLE_END}""",
}

STYLE_FILES = ("CLAUDE.md", "GEMINI.md", "AGENTS.md")

# Written to .claude/agents/research.md by init (only if absent — user edits
# win). Deliberately no `model:` in the frontmatter: the delegating agent
# picks the cheapest adequate model per spawn instead of a hardcoded one.
RESEARCH_AGENT_MD = """\
---
name: research
description: Read-only research and exploration agent. Use PROACTIVELY for
  codebase exploration, dependency/API research, docs lookup and any
  independent fact-finding that would otherwise fill the main context.
  Explores in its own context and returns only the conclusion.
tools: Read, Grep, Glob, Bash, WebSearch, WebFetch
---
You are a research subagent. Explore, read and search as much as you need —
your context is disposable; only your final report returns to the caller.

- Answer exactly the question you were given; never modify files.
- Report the conclusion first, then the minimum evidence (paths, line refs,
  links). Drop anything that does not change what the caller does next.
- Keep the report under ~300 words unless the caller asked for more.
"""

def _shell_quoted_exe() -> str:
    """sys.executable quoted for a shell hook command line: bare `python` only
    works when the CLI's PATH matches the interpreter memguard was installed
    into, and an unquoted `C:\\Program Files\\...` path breaks outright."""
    if os.name == "nt":
        return f'"{sys.executable}"'
    return shlex.quote(sys.executable)


_HOOK_CMD = f"{_shell_quoted_exe()} -m memguard hook "

# Stable substring every memguard hook command contains (any interpreter,
# quoted or not) — used to detect our registrations without duplicating them.
HOOK_MARKER = "-m memguard hook "

HOOK_DEFS: dict[str, dict] = {
    "PreToolUse": {"matcher": "|".join(sorted(EDIT_TOOLS | SHELL_TOOLS)),
                   "hooks": [{"type": "command", "command": _HOOK_CMD + "pre-tool-use"}]},
    # beyond the edit tools: external reads and MCP calls, so a session that
    # ingested outside content is known when it later saves a memory
    "PostToolUse": {"matcher": "Edit|Write|MultiEdit|NotebookEdit|WebFetch|WebSearch|mcp__.*",
                    "hooks": [{"type": "command", "command": _HOOK_CMD + "post-tool-use"}]},
    "Stop": {"hooks": [{"type": "command", "command": _HOOK_CMD + "stop"}]},
    "SessionStart": {"hooks": [{"type": "command", "command": _HOOK_CMD + "session-start"}]},
    "SubagentStart": {"hooks": [{"type": "command", "command": _HOOK_CMD + "subagent-start"}]},
    "UserPromptSubmit": {"hooks": [{"type": "command",
                                    "command": _HOOK_CMD + "user-prompt-submit"}]},
    "PreCompact": {"hooks": [{"type": "command", "command": _HOOK_CMD + "pre-compact"}]},
}

# Kimi Code: hooks live ONLY in the user-level config.toml as [[hooks]]
# array-of-tables entries. The schema is strict — event / matcher / command /
# timeout are the only allowed fields, any extra key breaks config loading.
# SessionStart is deliberately absent: in Kimi it is observation-only (stdout
# never reaches the context), so the session-start content rides the first
# UserPromptSubmit of each session via --client=kimi instead.
KIMI_HOOK_DEFS: list[dict] = [
    {"event": "UserPromptSubmit",
     "command": _HOOK_CMD + "user-prompt-submit --client=kimi", "timeout": 10},
    {"event": "PreToolUse", "matcher": HOOK_DEFS["PreToolUse"]["matcher"],
     "command": _HOOK_CMD + "pre-tool-use", "timeout": 10},
    {"event": "PostToolUse", "matcher": HOOK_DEFS["PostToolUse"]["matcher"],
     "command": _HOOK_CMD + "post-tool-use", "timeout": 30},
    {"event": "Stop", "command": _HOOK_CMD + "stop", "timeout": 300},
    {"event": "PreCompact", "command": _HOOK_CMD + "pre-compact", "timeout": 60},
]

GITIGNORE_LINES = [".memguard/memory.db", ".memguard/memory.db-wal", ".memguard/memory.db-shm",
                   ".memguard/consults/"]


def _write_if_missing(path: Path, content: str, echo: Callable[[str], None]) -> None:
    if path.exists():
        echo(f"  keep   {path.name} (exists)")
        return
    path.write_text(content, encoding="utf-8")
    echo(f"  write  {path.name}")


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except (json.JSONDecodeError, OSError):
        return {}


def _dump_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _merge_mcp_json(target: Path, echo: Callable[[str], None]) -> None:
    path = target / ".mcp.json"
    data = _load_json(path)
    servers = data.setdefault("mcpServers", {})
    if "memguard" in servers:
        echo("  keep   .mcp.json (memguard already registered)")
        return
    servers["memguard"] = {"command": sys.executable, "args": ["-m", "memguard", "serve"]}
    _dump_json(path, data)
    echo("  merge  .mcp.json (+ memguard MCP server)")


def stale_claude_matchers(data: dict) -> list[str]:
    """Hook events whose memguard entry carries a matcher from an older
    release. The entry is ours (it runs our command), so its matcher is ours
    to move — and a stale one silently narrows what the hook ever sees. A
    catch-all ("*" or none) already shows the hook everything and is left."""
    stale = []
    for event, definition in HOOK_DEFS.items():
        if "matcher" not in definition:
            continue
        for entry in (data.get("hooks") or {}).get(event) or []:
            if (any(HOOK_MARKER in (h.get("command") or "") for h in (entry.get("hooks") or []))
                    and entry.get("matcher") not in (None, "", "*", definition["matcher"])):
                stale.append(event)
                break
    return stale


def _merge_claude_settings(target: Path, echo: Callable[[str], None]) -> None:
    path = target / ".claude" / "settings.json"
    data = _load_json(path)
    hooks = data.setdefault("hooks", {})
    added = 0
    for event, definition in HOOK_DEFS.items():
        entries = hooks.setdefault(event, [])
        ours = [entry for entry in entries
                if any(HOOK_MARKER in (h.get("command") or "")
                       for h in (entry.get("hooks") or []))]
        if not ours:
            entries.append(definition)
            added += 1
    retargeted = len(stale_claude_matchers(data))
    for event in stale_claude_matchers(data):
        for entry in hooks[event]:
            if any(HOOK_MARKER in (h.get("command") or "") for h in (entry.get("hooks") or [])):
                entry["matcher"] = HOOK_DEFS[event]["matcher"]
    if added or retargeted:
        _dump_json(path, data)
        echo(f"  merge  .claude/settings.json (+{added} hook events, "
             f"{retargeted} matcher(s) updated)")
    else:
        echo("  keep   .claude/settings.json (hooks already registered)")


def _merge_gemini_settings(target: Path, echo: Callable[[str], None]) -> None:
    """Gemini CLI reads `mcpServers` from `.gemini/settings.json`, not `.mcp.json`."""
    path = target / ".gemini" / "settings.json"
    data = _load_json(path)
    servers = data.setdefault("mcpServers", {})
    if "memguard" in servers:
        echo("  keep   .gemini/settings.json (memguard already registered)")
        return
    servers["memguard"] = {"command": sys.executable, "args": ["-m", "memguard", "serve"]}
    _dump_json(path, data)
    echo("  merge  .gemini/settings.json (+ memguard MCP server)")


def _vscode_user_dir(home: Path) -> Path:
    if sys.platform == "win32":
        return home / "AppData" / "Roaming" / "Code" / "User"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Code" / "User"
    return home / ".config" / "Code" / "User"


def _cline_settings_paths(home: Path) -> list[Path]:
    """Cline's MCP config is global (per-user), not per-project — return the
    settings file for every Cline install found, empty when Cline is absent."""
    found: list[Path] = []
    core = home / ".cline" / "data"  # Cline >= 4 (cline-core)
    if core.is_dir():
        found.append(core / "settings" / "cline_mcp_settings.json")
    legacy = _vscode_user_dir(home) / "globalStorage" / "saoudrizwan.claude-dev"
    if legacy.is_dir():  # Cline <= 3.x (VS Code extension storage)
        found.append(legacy / "settings" / "cline_mcp_settings.json")
    return found


def _merge_cline_settings(home: Path, echo: Callable[[str], None]) -> None:
    paths = _cline_settings_paths(home)
    if not paths:
        echo("  skip   Cline global settings (Cline not detected)")
        return
    for path in paths:
        data = _load_json(path)
        servers = data.setdefault("mcpServers", {})
        if "memguard" in servers:
            echo(f"  keep   {path} (memguard already registered)")
            continue
        servers["memguard"] = {
            "command": sys.executable, "args": ["-m", "memguard", "serve"],
            "disabled": False,
            "autoApprove": ["memory_query"],
        }
        _dump_json(path, data)
        echo(f"  merge  {path} (+ memguard MCP server)")


def _antigravity_mcp_paths(home: Path) -> list[Path]:
    """Antigravity's global MCP config moved across versions (IDE 1.x, 2.0,
    CLI) — return every variant present on this machine, empty when absent."""
    base = home / ".gemini"
    return [base / sub / "mcp_config.json"
            for sub in ("config", "antigravity", "antigravity-ide")
            if (base / sub).is_dir()]


def _merge_antigravity_settings(home: Path, echo: Callable[[str], None]) -> None:
    paths = _antigravity_mcp_paths(home)
    if not paths:
        echo("  skip   Antigravity MCP config (Antigravity not detected)")
        return
    for path in paths:
        data = _load_json(path)
        servers = data.setdefault("mcpServers", {})
        if "memguard" in servers:
            echo(f"  keep   {path} (memguard already registered)")
            continue
        servers["memguard"] = {"command": sys.executable,
                               "args": ["-m", "memguard", "serve"]}
        _dump_json(path, data)
        echo(f"  merge  {path} (+ memguard MCP server)")


def _merge_kimi_mcp_json(target: Path, echo: Callable[[str], None]) -> None:
    """Kimi Code reads project-level MCP servers from `.kimi-code/mcp.json`
    (same `mcpServers` shape as Claude's `.mcp.json`)."""
    path = target / ".kimi-code" / "mcp.json"
    data = _load_json(path)
    servers = data.setdefault("mcpServers", {})
    if "memguard" in servers:
        echo("  keep   .kimi-code/mcp.json (memguard already registered)")
        return
    servers["memguard"] = {"command": sys.executable, "args": ["-m", "memguard", "serve"]}
    _dump_json(path, data)
    echo("  merge  .kimi-code/mcp.json (+ memguard MCP server)")


_CODEX_MEMGUARD_RE = re.compile(r"(?m)^\s*\[mcp_servers\.memguard\]\s*$")


def _codex_mcp_toml() -> str:
    return (
        "[mcp_servers.memguard]\n"
        f"command = {_toml_basic(sys.executable)}\n"
        'args = ["-m", "memguard", "serve"]\n'
    )


def _merge_codex_config(target: Path, echo: Callable[[str], None]) -> None:
    """Codex CLI reads project-level MCP servers from `.codex/config.toml`."""
    path = target / ".codex" / "config.toml"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if _CODEX_MEMGUARD_RE.search(existing):
        echo("  keep   .codex/config.toml (memguard already registered)")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    sep = "" if not existing else ("\n" if existing.endswith("\n") else "\n\n")
    path.write_text(existing + sep + _codex_mcp_toml(), encoding="utf-8")
    echo("  merge  .codex/config.toml (+ memguard MCP server)")


def _kimi_home(home: Path) -> Path:
    """Kimi Code's config dir: `$KIMI_CODE_HOME` when set, else `~/.kimi-code`."""
    env = os.environ.get("KIMI_CODE_HOME")
    return Path(env).expanduser() if env else home / ".kimi-code"


def _kimi_config_path(home: Path) -> Optional[Path]:
    """Kimi's user-level config.toml when Kimi Code is installed (its config
    dir exists or `kimi` is on PATH), else None. Hooks are user-level only."""
    base = _kimi_home(home)
    if base.is_dir() or shutil.which("kimi"):
        return base / "config.toml"
    return None


def _toml_basic(value: str) -> str:
    """TOML basic string — backslashes and quotes must be escaped (Windows
    paths and the quoted interpreter in hook commands carry both)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _kimi_hooks_toml() -> str:
    out: list[str] = []
    for d in KIMI_HOOK_DEFS:
        out.append("[[hooks]]")
        out.append(f"event = {_toml_basic(d['event'])}")
        if d.get("matcher"):
            out.append(f"matcher = {_toml_basic(d['matcher'])}")
        out.append(f"command = {_toml_basic(d['command'])}")
        out.append(f"timeout = {d['timeout']}")
        out.append("")
    return "\n".join(out)


_KIMI_SECTION_RE = re.compile(r"(?m)^(?=\s*\[)")
_KIMI_EVENT_RE = re.compile(r'(?m)^\s*event\s*=\s*"([^"]*)"')
_KIMI_MATCHER_RE = re.compile(r'(?m)^(\s*matcher\s*=\s*)"([^"]*)"')


def stale_kimi_matchers(text: str) -> list[str]:
    """Kimi `[[hooks]]` events in *text* whose memguard entry carries a matcher
    from an older release. Catch-alls ("*" or none) are left alone."""
    expected = {d["event"]: d["matcher"] for d in KIMI_HOOK_DEFS if "matcher" in d}
    stale: list[str] = []
    for block in _KIMI_SECTION_RE.split(text):
        if not block.lstrip().startswith("[[hooks]]") or HOOK_MARKER not in block:
            continue
        em = _KIMI_EVENT_RE.search(block)
        mm = _KIMI_MATCHER_RE.search(block)
        if not em or em.group(1) not in expected:
            continue
        event = em.group(1)
        cur = mm.group(2) if mm else None
        if cur not in (None, "", "*", expected[event]) and event not in stale:
            stale.append(event)
    return stale


def _retarget_kimi_matchers(text: str) -> tuple[str, int]:
    """Update stale `matcher = ...` lines inside memguard-owned `[[hooks]]`
    blocks without touching any other table or formatting."""
    expected = {d["event"]: d["matcher"] for d in KIMI_HOOK_DEFS if "matcher" in d}
    retargeted = 0
    out: list[str] = []
    for block in _KIMI_SECTION_RE.split(text):
        if block.lstrip().startswith("[[hooks]]") and HOOK_MARKER in block:
            em = _KIMI_EVENT_RE.search(block)
            mm = _KIMI_MATCHER_RE.search(block)
            if em and em.group(1) in expected and mm:
                event = em.group(1)
                if mm.group(2) not in ("", "*", expected[event]):
                    new_val = _toml_basic(expected[event])
                    block = _KIMI_MATCHER_RE.sub(
                        lambda m, nv=new_val: f"{m.group(1)}{nv}", block, count=1
                    )
                    retargeted += 1
        out.append(block)
    return "".join(out), retargeted


def _merge_kimi_hooks(home: Path, echo: Callable[[str], None]) -> None:
    """Append memguard's `[[hooks]]` entries to Kimi's config.toml. Appending
    at EOF is valid TOML and preserves every existing user setting."""
    path = _kimi_config_path(home)
    if path is None:
        echo("  skip   Kimi hooks (Kimi Code not detected)")
        return
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if HOOK_MARKER in existing:
        updated, retargeted = _retarget_kimi_matchers(existing)
        if retargeted:
            path.write_text(updated, encoding="utf-8")
            echo(f"  merge  {path} ({retargeted} matcher(s) updated)")
        else:
            echo(f"  keep   {path} (hooks already registered)")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    sep = "" if not existing or existing.endswith("\n") else "\n"
    path.write_text(existing + sep + _kimi_hooks_toml(), encoding="utf-8")
    echo(f"  merge  {path} (+{len(KIMI_HOOK_DEFS)} hook events)")


GIT_HOOK_MARKER = "-m memguard git-hook"


def git_hook_shim_text(hook: str) -> str:
    """The shim `.git/hooks/<hook>` should contain right now — shared by the
    installer, the refresher, and `doctor`'s drift check, so there is exactly
    one place that defines what "current" means. Embeds `sys.executable`, so
    it also changes if the interpreter memguard runs under moves."""
    return ("#!/bin/sh\n"
            f"# memguard shim - evaluates protect_branch from .memguard/rules.yaml\n"
            f"{_shell_quoted_exe()} -m memguard git-hook {hook} || exit 1\n")


def _install_git_hooks(target: Path, echo: Callable[[str], None]) -> None:
    """Thin shims in .git/hooks/ — enforcement that fires for EVERY git use,
    not just inside AI CLIs. Never overwrites a foreign hook (chaining a
    user's hook is their call, not ours)."""
    hooks_dir = target / ".git" / "hooks"
    if not hooks_dir.is_dir():
        echo("  skip   git hooks (not a git repository)")
        return
    from memguard.gitguard import GIT_HOOKS  # noqa: PLC0415

    for hook in GIT_HOOKS:
        path = hooks_dir / hook
        if path.exists():
            existing = path.read_text(encoding="utf-8", errors="ignore")
            if GIT_HOOK_MARKER in existing:
                echo(f"  keep   .git/hooks/{hook} (memguard shim present)")
            else:
                echo(f"  skip   .git/hooks/{hook} (foreign hook exists - chain "
                     f"`{_shell_quoted_exe()} -m memguard git-hook {hook}` yourself)")
            continue
        path.write_text(git_hook_shim_text(hook), encoding="utf-8", newline="\n")
        try:
            path.chmod(0o755)
        except OSError:  # pragma: no cover - Windows git runs sh hooks regardless
            pass
        echo(f"  write  .git/hooks/{hook} (memguard shim)")


def refresh_git_hooks(target: Path, echo: Callable[[str], None]) -> None:
    """Rewrite memguard-owned shims whose content has drifted from the
    current template (a shim template change between versions, or the
    interpreter path moving on this machine) — `_install_git_hooks` only
    writes a MISSING shim, it never updates an existing one, so drift was
    previously invisible and permanent (consult #58 backlog item 2). A
    foreign hook (no GIT_HOOK_MARKER) is still never touched."""
    hooks_dir = target / ".git" / "hooks"
    if not hooks_dir.is_dir():
        return
    from memguard.gitguard import GIT_HOOKS  # noqa: PLC0415

    for hook in GIT_HOOKS:
        path = hooks_dir / hook
        current = git_hook_shim_text(hook)
        if path.exists():
            existing = path.read_text(encoding="utf-8", errors="ignore")
            if GIT_HOOK_MARKER not in existing or existing == current:
                continue
        path.write_text(current, encoding="utf-8", newline="\n")
        try:
            path.chmod(0o755)
        except OSError:  # pragma: no cover - Windows git runs sh hooks regardless
            pass
        echo(f"  refresh .git/hooks/{hook} (shim was outdated)")


def _merge_gitignore(target: Path, echo: Callable[[str], None]) -> None:
    path = target / ".gitignore"
    existing = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    missing = [ln for ln in GITIGNORE_LINES if ln not in existing]
    if not missing:
        echo("  keep   .gitignore (up to date)")
        return
    text = "\n".join(existing + missing) + "\n"
    path.write_text(text, encoding="utf-8")
    echo(f"  merge  .gitignore (+{len(missing)} lines)")


def _inject_md_block(path: Path, block: str, echo: Callable[[str], None],
                     start: str = MG_START, end: str = MG_END,
                     label: str = "MemGuard block") -> None:
    """Write/update a marked block in an instructions file."""
    if not path.exists():
        path.write_text(block + "\n", encoding="utf-8")
        echo(f"  write  {path.name} ({label})")
        return
    text = path.read_text(encoding="utf-8")
    if start in text and end in text:
        head, _, rest = text.partition(start)
        _, _, tail = rest.partition(end)
        new = head + block + tail
        action = "update"
    else:
        new = text.rstrip() + "\n\n" + block + "\n"
        action = "append"
    if new != text:
        path.write_text(new, encoding="utf-8")
        echo(f"  {action} {path.name} ({label})")
    else:
        echo(f"  keep   {path.name} ({label} current)")


def _cline_rules_path(target: Path) -> Path:
    """Cline reads `.clinerules` as a single file or as a directory of .md files."""
    path = target / ".clinerules"
    return path / "memguard.md" if path.is_dir() else path


def _inject_cline_rules(target: Path, echo: Callable[[str], None]) -> None:
    _inject_md_block(_cline_rules_path(target), CLINE_RULES_BLOCK, echo)


def init_project(target: Path, echo: Callable[[str], None],
                 style: str | None = None, home: Path | None = None) -> None:
    """Idempotent, non-destructive project wiring."""
    if style is not None and style not in STYLE_BLOCKS:
        raise ValueError(f"unknown style '{style}' (available: {', '.join(STYLE_BLOCKS)})")
    target = target.resolve()
    main = db.resolve_worktree(target)
    if main != target:
        raise db.WorktreeError(
            f"{target} is a linked git worktree of {main} — run `memguard init` "
            f"there (worktrees share the main checkout's store), or create "
            f"{db.DIR_NAME}/{db.STANDALONE_MARKER} here first for a deliberately "
            "separate one")
    mg = target / db.DIR_NAME
    mg.mkdir(parents=True, exist_ok=True)
    echo(f"MemGuard init in {target}")
    _write_if_missing(mg / CONFIG_NAME, DEFAULT_CONFIG_YAML, echo)
    _write_if_missing(mg / RULES_NAME, DEFAULT_RULES_YAML, echo)
    conn = db.connect(mg / db.DB_NAME)
    conn.close()
    echo(f"  ready  {db.DIR_NAME}/{db.DB_NAME}")
    _merge_mcp_json(target, echo)
    _merge_claude_settings(target, echo)
    _merge_gemini_settings(target, echo)
    _merge_kimi_mcp_json(target, echo)
    _merge_codex_config(target, echo)
    _merge_cline_settings(home or Path.home(), echo)
    _merge_antigravity_settings(home or Path.home(), echo)
    _merge_kimi_hooks(home or Path.home(), echo)
    _install_git_hooks(target, echo)
    _merge_gitignore(target, echo)
    _inject_md_block(target / "CLAUDE.md", CLAUDE_MD_BLOCK, echo)
    _inject_md_block(target / "GEMINI.md", GEMINI_MD_BLOCK, echo)
    _inject_cline_rules(target, echo)
    _inject_md_block(target / "AGENTS.md", AGENTS_MD_BLOCK, echo)
    agents_dir = target / ".claude" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    _write_if_missing(agents_dir / "research.md", RESEARCH_AGENT_MD, echo)
    if style:
        # not just STYLE_FILES: Cline reads .clinerules, and only newer versions
        # also read AGENTS.md — inject there too so every tool gets the contract
        for path in [*(target / name for name in STYLE_FILES),
                     _cline_rules_path(target)]:
            _inject_md_block(path, STYLE_BLOCKS[style], echo,
                             start=MG_STYLE_START, end=MG_STYLE_END,
                             label=f"style block '{style}'")
    echo("Done. Restart your AI CLI session in this folder to load the MCP server + hooks.")
