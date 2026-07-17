<!-- MEMGUARD:START -->
## MemGuard (memory + rules)
Persistent project memory via MCP tools (`memory_search`, `memory_add`,
`memory_context`):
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
- Division of labor across models: YOU (the expensive model) plan, decide,
  review and test; the WRITING of non-trivial code goes to a cheap model via
  the `code_delegate` tool (self-contained task + the relevant existing code in
  `context`). Check `models_list` once per session and pick the model per task
  with the `model` argument — a coding model to write code, a stronger
  reasoning model to review or draft tests. Review every draft before applying
  — you own the result. If a tool answers "unavailable", write the code
  yourself.
- When compacting the conversation, the summary MUST preserve: the list of
  files modified this session, the exact commands used to build/test, and the
  current goal + next step (mirror them into `handoff_set` before compaction).
- Hard rules live in `.memguard/rules.yaml` and are hook-enforced — if a tool call
  is blocked, adjust the approach instead of retrying the same call.
<!-- MEMGUARD:END -->
