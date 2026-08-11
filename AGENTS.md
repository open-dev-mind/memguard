<!-- MEMGUARD:START -->
## MemGuard (memory + rules)
Persistent project memory via the `memguard` MCP server (`memory_query`,
`memory_add`):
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
  next session and for every other tool.
- Work state lives in the `handoff` + `questions` tools, injected at every
  session start: read them first.
- Before finishing a task or running low on context, update the `handoff`
  (goal / progress / next step) so the next session continues, not restarts.
- Raise any unresolved concern or conflict with `questions` (add); it stays
  surfaced until closed — close it (`questions` close) the moment it's
  resolved instead of letting it pile up in every future session.
- Before a big decision (design, architecture, a plan or diff worth a second
  opinion), fan it out with the `consult` tool: a self-contained question plus
  the relevant material in `context` — the panel is stateless and sees
  nothing about this repo beyond what you send it, so don't ask about
  codebase specifics without supplying them. The configured panel answers
  into `.memguard/consults/`; read the files you need and synthesize yourself
  — you own the conclusion.
- Leave `panel` unset even though the tool accepts it — panel and spending
  are configured by the human in `config.yaml`, never chosen by you. If the
  tool answers "unavailable", proceed on your own judgment.
- The server resolves the project from its working directory; if it runs with
  a cwd outside this project (registered globally), pass `project_dir` (this
  project's absolute root path) with every memguard tool call.
- Hard rules live in `.memguard/rules.yaml`. Where the memguard hooks are
  registered they are enforced outside the model — a blocked tool call means:
  adjust the approach, do not retry the same call, and do not perform the
  blocked action through another tool instead. Without hooks, read
  `rules.yaml` at session start and treat every enabled rule as a hard
  constraint yourself.
<!-- MEMGUARD:END -->
