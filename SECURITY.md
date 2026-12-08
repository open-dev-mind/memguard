# Security Policy

## Security Model & Scope

MemGuard provides two security-related layers for AI coding agents:

1. **Out-of-model deterministic guardrails (`.memguard/rules.yaml`)**
   - Enforced by CLI hooks (`PreToolUse`, `PostToolUse`, `Stop`) and git hooks (`.git/hooks/pre-commit`, `.git/hooks/pre-push`) where the host tool supports them.
   - **Fail-open design:** an internal hook error logs to stderr and never permanently bricks a developer's workflow.
   - **Self-protection (`memguard-self-protection`):** file editing tools (`Edit`, `Write`, `MultiEdit`) are blocked from modifying `.memguard/rules.yaml` and `.memguard/config.yaml` unless `rules.allow_self_edit: true` is set by a human. Note that this is an edit-tool guard, **not an OS-level sandbox** — a shell command can still mutate files unless OS/container sandboxing is used.

2. **Memory Hygiene & Supply-Chain Checks**
   - **Secret redaction:** API keys, private keys, and tokens matching built-in patterns are replaced with `[REDACTED:<kind>]` before saving to `.memguard/memory.db` or exporting to `.memguard/shared.jsonl`.
   - **Taint tracking (`[unverified]`):** memories written in sessions that previously ingested external web or third-party MCP content are labeled `[unverified]` until explicitly trusted via `memguard annotate <id> --trust`.
   - **Foreign MCP auditing (`memguard doctor`):** audits third-party MCP servers in project configs for inline secrets in `env`/`args` and unpinned `npx`/`bunx`/`uvx` packages.

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities.
Instead, report security issues privately through GitHub Security Advisories:

- <https://github.com/open-dev-mind/memguard/security/advisories/new>

Include steps to reproduce, the affected MemGuard version (`memguard --version`), and any relevant rule or hook configuration.
