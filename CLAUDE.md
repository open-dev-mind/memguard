<!-- MEMGUARD:START -->
## MemGuard (memory + rules)
Persistent project memory via MCP tools (`memory_query`, `memory_add`):
- BEFORE starting any non-trivial task: `memory_query` —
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
- Work state lives in the `handoff` + `questions` tools, injected at every
  session start: read them first.
- Before finishing a task or running low on context, update the `handoff`
  (goal / progress / next step) so the next session continues, not restarts.
- Raise any unresolved concern or conflict with `questions` (add); it stays
  surfaced until closed. Do not silently drop open questions.
- Before a big decision (design, architecture, a plan or diff worth a second
  opinion), fan it out with the `consult` tool: a self-contained question plus
  the relevant material in `context`. The configured panel answers into
  `.memguard/consults/`; read the files you need and synthesize yourself — you
  own the conclusion. Panel and spending are configured by the human in
  `config.yaml`, never chosen by you. If the tool answers "unavailable",
  proceed on your own judgment.
- When compacting the conversation, the summary MUST preserve: the list of
  files modified this session, the exact commands used to build/test, and the
  current goal + next step (mirror them into the `handoff` tool before compaction).
- Hard rules live in `.memguard/rules.yaml` and are hook-enforced — if a tool call
  is blocked, adjust the approach instead of retrying the same call.
<!-- MEMGUARD:END -->
