**English** | [Polski](README.pl.md)

# MemGuard

[![CI](https://github.com/open-dev-mind/memguard/actions/workflows/ci.yml/badge.svg)](https://github.com/open-dev-mind/memguard/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

**Out-of-model guardrails and shared, token-budgeted project memory for AI coding agents.**

Prompt rules in `CLAUDE.md` or `AGENTS.md` compete with code for attention and fade during context compaction. MemGuard solves discipline and cross-tool amnesia with two zero-SaaS local layers:

1. **Deterministic Guardrails (`.memguard/rules.yaml`)** — enforced *outside the model* by CLI hooks and git shims, costing ~0 tokens.
2. **Shared Project Memory (`.memguard/memory.db`)** — one SQLite + FTS5 + vector store per repo, exposed over **MCP (`stdio`)** to every CLI tool working on the same codebase (**OpenAI Codex CLI**, **Claude Code**, **Kimi Code**, **Gemini CLI / Antigravity**, **Cline**) with strict token budgets.

```text
┌─────────────────────────── repository ───────────────────────────┐
│  .memguard/                                                      │
│    memory.db      ← local memory (SQLite + FTS5 + vectors, WAL)  │
│    rules.yaml     ← declarative guardrails                       │
│    config.yaml    ← token budgets, embeddings, panel settings    │
├──────────────────────────────────────────────────────────────────┤
│  MCP (memory_query/add, handoff, consult) ← Codex, Claude, ...   │
│  Hooks (PreToolUse, PostToolUse, Stop)    ← deterministic rules  │
└──────────────────────────────────────────────────────────────────┘
```

---

## Quickstart

Requires **Python 3.10+** (works on Linux, macOS, and Windows).

```bash
pip install memguard-mcp
memguard --version
```

The PyPI distribution is `memguard-mcp`; the command and the import package are `memguard`.

Initialize inside any repository (idempotent and non-destructive — merges alongside your existing settings):

```bash
cd /path/to/your/project
memguard init .
memguard doctor
```

Restart your AI CLI session in that directory so it loads the MCP server and hooks.

> **API keys:** Everything works offline out of the box with local SQLite **FTS5** search and zero keys. Setting `NVIDIA_API_KEY` (or `provider: local` with `memguard-mcp[local-embeddings]`) adds semantic vector recall and reranking.

---

## Supported AI Clients

`memguard init` and `memguard doctor` report a **Capability Matrix** showing exactly which layer each client receives:

| Client | Configuration Wired by `init` | Guardrails & Recall Tier |
|---|---|---|
| **Claude Code** | `.mcp.json`, `.claude/settings.json` (7 hooks), `CLAUDE.md` | **Full:** out-of-model hook enforcement + automatic per-prompt/pre-edit recall + ROI tracking |
| **Kimi Code CLI** | `.kimi-code/mcp.json`, `~/.kimi-code/config.toml` (5 hooks), `AGENTS.md` | **Full:** out-of-model hook enforcement + automatic recall |
| **OpenAI Codex CLI** | `.codex/config.toml` (`[mcp_servers.memguard]`), `AGENTS.md` | **Index + Rules Prompt:** MCP memory tools + git hooks (`.git/hooks/*`); `rules.yaml` self-enforced via `AGENTS.md` |
| **Gemini CLI / Antigravity** | `.gemini/settings.json` / `~/.gemini/*/mcp_config.json`, `GEMINI.md` | **Index + Rules Prompt:** MCP memory tools + git hooks; `rules.yaml` self-enforced |
| **Cline (VS Code)** | Global `cline_mcp_settings.json`, `.clinerules` | **Index + Rules Prompt:** MCP memory tools (with `project_dir`) + git hooks |

Use `memguard init --style fable .` to also inject a consistent behavioral contract across `CLAUDE.md`, `GEMINI.md`, `AGENTS.md`, and `.clinerules`.

---

## Layer 1: Deterministic Guardrails

Edit `.memguard/rules.yaml` directly — rules take effect on the next tool or git call without re-running `init`:

| Rule Type | Trigger | Effect |
|---|---|---|
| `block_paths` | Before file edit | Blocks edits to matching globs (e.g. `.env`, `**/*.pem`, `.git/**`) |
| `block_commands` | Before shell command | Blocks matching command regexes (`git push --force`, destructive `rm`/`Remove-Item`) |
| `protect_branch` | Git `pre-commit` / `pre-push` | Blocks commits/pushes on protected branches (`main`, `master`) |
| `run_after_edit` | After file edit | Runs formatter/linter command for matching globs (`{file}` placeholder) |
| `require_before_stop` | Turn end (`Stop`) | Blocks stopping while a verification command (e.g. `pytest`) fails, with loop guard |
| `protect_tests` | Before editing test files | Blocks overwriting existing tests or altering existing test functions |
| `confine_to_project` | Before file edit | Blocks edits outside the repository root |

All hooks are **fail-open** by design and include **self-protection (`memguard-self-protection`)**: file-edit tools cannot modify `.memguard/rules.yaml` or `.memguard/config.yaml` unless a human sets `rules.allow_self_edit: true`. See [SECURITY.md](SECURITY.md) for the exact security boundary.

---

## Layer 2: Shared Project Memory & Recall

Memory is organized around precision, token frugality, and dead-end prevention:

- **Typed memories:** `architecture`, `decision`, `convention`, `bugfix`, `failure`, `pattern`, `preference`, plus project (`<repo>/.memguard/`) and personal (`~/.memguard/`) scopes.
- **Negative knowledge (`failure` + `--intent` + `anchor`):** Saves dead ends indexed by affirmative search intent (`"how to mock filesystem in CI"`) and file/regex anchors (`tests/**`, `grep:...`). A **déjà-vu pre-edit gate** surfaces active `failure` notes *before* an agent repeats the same mistake on an anchored file.
- **Token-budgeted injection:** `SessionStart` injects a compact ~250-token micro-index; per-prompt recall injects pointer stubs (`-> memory_get(12)`) rather than dumping full entries. Long memories are chunked (`memory_chunks`) so trailing facts stay searchable.
- **Hygiene & provenance:** Secrets matching API/key patterns are automatically redacted (`[REDACTED:<kind>]`). Memories saved after reading web or third-party MCP content are flagged `[unverified]` until cleared with `memguard annotate <id> --trust`.
- **Session continuity:** `handoff` and `questions` keep work state and unresolved blockers across `/clear` and context compaction (`PreCompact`).
- **Evaluation & ROI:** Measure recall offline (`memguard bench benchmarks/recall.yaml`), track injected-vs-used memory ROI (`memguard roi`), audit causal impact (`memguard contrast`), or fan out design reviews to external models (`memguard consult`).

---

## Team Sharing via Git

- **Commit:** `.memguard/rules.yaml`, `.memguard/config.yaml`, `.codex/config.toml`, `.mcp.json`, `.claude/settings.json`, `.gemini/settings.json`, `.kimi-code/mcp.json`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`.
- **Keep local (`.gitignore`d):** `.memguard/memory.db*`, `.memguard/consults/`.
- **Optional git-backed team memory:** Run `memguard export` to write deterministic, secret-redacted records into `.memguard/shared.jsonl` (configured with `merge=union` in `.gitattributes`). Other machines auto-import updates on `SessionStart` (`share.auto_import: true`) or manually via `memguard import`.

---

## Key CLI Commands

```bash
memguard init .                              # Wire repo configs, MCP servers, hooks, and .gitignore
memguard doctor [--no-probe] [--fix]         # Diagnose registrations, DB health, and foreign MCP safety
memguard add "..." --type=decision           # Save a decision manually (--scope=user for ~/.memguard)
memguard search "auth" --mode=hybrid         # Search project + user memory (fts | vector | hybrid)
memguard context --budget=1500 --query="..." # Print budgeted context block for any tool
memguard bench benchmarks/recall.yaml        # Measure recall hit-rate and MRR offline
memguard report                              # Usage, anchor drift, ROI, and rule-trigger report
memguard rules show | memguard rules check   # Inspect and validate .memguard/rules.yaml
```

---

## Development

```bash
pip install -e ".[dev]"
python -m ruff check .
python -m pytest -q
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines, [CHANGELOG.md](CHANGELOG.md) for release history, [docs/OVERVIEW.md](docs/OVERVIEW.md) for a deep dive, and [README.pl.md](README.pl.md) for the Polish guide.

## License

[MIT](LICENSE)
