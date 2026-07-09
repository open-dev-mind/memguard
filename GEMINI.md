<!-- MEMGUARD:START -->
## MemGuard (memory + rules)
Persistent project memory via the `memguard` MCP server (`memory_search`,
`memory_add`, `memory_context`):
- BEFORE starting any non-trivial task: `memory_search` (or `memory_context`) —
  do not re-derive prior decisions or conventions from scratch.
- SAVE with `memory_add` (one concise fact per call) the moment you:
  fix a non-obvious bug (save the root cause), choose a library/architecture
  (save the decision + why), establish a convention, or the user states a
  preference.
- Do NOT save what the code, config or git history already shows.
  Memory is shared by all AI tools working on this project.
- BEFORE reporting a task finished: if you made any decision along the way,
  confirm it is saved (memory_add) — an unsaved decision is lost for the
  next session and for every other tool.
- Read `.memguard/rules.yaml` at session start and treat every enabled rule as a
  hard constraint. There are no enforcement hooks in this CLI — YOU are the
  enforcement.
<!-- MEMGUARD:END -->
