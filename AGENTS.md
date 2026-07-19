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
- Work state lives in the handoff + open-questions tools, injected at every
  session start: read them first (`handoff_get`, `questions_list`).
- Before finishing a task or running low on context, call `handoff_set`
  (goal / progress / next step) so the next session continues, not restarts.
- Raise any unresolved concern or conflict with `question_add`; it stays
  surfaced until you `question_close` it. Do not silently drop open questions.
- Before a big decision (design, architecture, a plan or diff worth a second
  opinion), fan it out with the `consult` tool: a self-contained question plus
  the relevant material in `context`. The configured panel answers into
  `.memguard/consults/`; read the files you need and synthesize yourself — you
  own the conclusion. Panel and spending are configured by the human in
  `config.yaml`, never chosen by you. If the tool answers "unavailable",
  proceed on your own judgment.
- The server resolves the project from its working directory; if it runs with
  a cwd outside this project (registered globally), pass `project_dir` (this
  project's absolute root path) with every memguard tool call.
- Hard rules live in `.memguard/rules.yaml`. Where the memguard hooks are
  registered they are enforced outside the model — a blocked tool call means:
  adjust the approach, do not retry the same call. Without hooks, read
  `rules.yaml` at session start and treat every enabled rule as a hard
  constraint yourself.
<!-- MEMGUARD:END -->
