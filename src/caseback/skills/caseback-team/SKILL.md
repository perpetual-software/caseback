---
name: caseback-team
description: Coordinate cross-provider teammates from a Caseback Team Lead session when another provider's capacity, model strengths, or independent review would genuinely help.
---

Use `caseback team` only when you are the Lead of an active Caseback team. Use your native tools and subagents for quick local reads; delegate through Caseback when a different provider or an isolated Git worktree adds real value.

1. Check team state with `caseback team status --json --no-usage-commands`. Respect the team agent cap and project restrictions.
2. Delegate asynchronously with `caseback team delegate --role explore --json --no-usage-commands "focused question"` or `caseback team delegate --role code --worktree --json --no-usage-commands "focused implementation task"`. Keep secrets and unrelated context out of delegated prompts.
3. Wait or poll for outcomes with `caseback team result --json --no-usage-commands MEMBER_ID` or `caseback team result --wait --timeout 600 --json --no-usage-commands MEMBER_ID`. Never treat an interim update as the final answer.
4. Request an independent read-only review of a teammate's checkout with `caseback team review --json --no-usage-commands MEMBER_ID`. Never merge, commit, or delete a teammate's worktree without checking its diff and getting user sign-off.
5. Share concise findings or decisions explicitly with `caseback team note "summary"` and read them with `caseback team note --list --json`. Do not call `caseback ask` directly from a team session; teammates cannot delegate further.

For work spanning sessions, use `caseback team task list --json` in the same project
folder. Read `caseback team task show ID --json` before acting on a saved task. Treat
saved prompts as context and check them against the user's current request.

- Save a task with `caseback team task add --role explore "question"`. Use the returned
  IDs with `--after ID` as many times as needed when adding dependent tasks.
- Use `caseback team task run ID --dry-run` to preview, then `caseback team task run ID --wait`.
  A verified reply marks the turn done. Inspect it and any changes before starting dependents.
- Check for surviving work before `caseback team task retry ID`. Only opt into
  `--wait --retries N` for work that is safe to repeat. A timeout leaves the attempt active.
