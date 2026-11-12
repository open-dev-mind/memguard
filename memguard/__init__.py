"""MemGuard — shared project memory for AI coding CLIs + hard-enforced rules.

Layer 1 (memory): one SQLite file per project, FTS5 + optional embeddings,
exposed to every MCP-capable CLI (Claude Code, Gemini CLI/Antigravity, Codex…)
plus token-budgeted automatic recall hooks.

Layer 2 (rules): declarative `rules.yaml` enforced by deterministic hooks —
critical rules stop depending on the model remembering them at all.
"""

__version__ = "0.12.1"
