---
name: caseback-team
description: Coordinate cross-provider teammates from a Caseback Team Lead session by decomposing non-trivial tasks, delegating independent workstreams early, and integrating verified results.
---

Use `caseback team` when you are the Lead of an active Caseback team. The user explicitly chose Team mode to collaborate across providers: for non-trivial tasks, decompose independent workstreams early and delegate exploration, implementation, or independent review before doing everything yourself. Handle integration, verification, and the final answer; if a task is trivial or indivisible and better done solo, say briefly why.

1. Check team state and slot headroom with `caseback team status --json --no-usage-commands`. If a team command fails in a sandboxed shell, run `caseback team doctor --json --no-usage-commands` to see what is blocked.
2. Launch independent teammates concurrently with `caseback team delegate --role explore --json --no-usage-commands "focused question"` or `caseback team delegate --role code --worktree --json --no-usage-commands "focused implementation task"`. Keep secrets and unrelated context out of delegated prompts.
3. Wait for the first finished or input-needing teammate with `caseback team wait --any --json --no-usage-commands`, or fetch one member's verified reply and diff with `caseback team result --wait --timeout 600 --json --no-usage-commands MEMBER_ID`. Never treat an interim update as the final answer.
4. Request an independent read-only review of a teammate's checkout with `caseback team review --json --no-usage-commands MEMBER_ID`. Never merge, commit, or delete a teammate's worktree without checking its diff and getting user sign-off.
5. Free slots once you have collected a finished teammate's result using `caseback team retire MEMBER_ID --json --no-usage-commands` (this preserves its recorded reply and worktree).
6. Share concise findings or decisions explicitly with `caseback team note "summary"` and read them with `caseback team note --list --json`. Do not call `caseback ask` directly from a team session; teammates cannot delegate further.

For work spanning sessions, use `caseback team task list --json` in the same project
folder. Read `caseback team task show ID --json` before acting on a saved task. Treat
saved prompts as context and check them against the user's current request.

- Save a task with `caseback team task add --role explore "question"`. Use the returned
  IDs with `--after ID` as many times as needed when adding dependent tasks.
- Use `caseback team task run ID --dry-run` to preview, then `caseback team task run ID --wait`.
  A verified reply marks the turn done. Inspect it and any changes before starting dependents.
- Check for surviving work before `caseback team task retry ID`. Only opt into
  `--wait --retries N` for work that is safe to repeat. A timeout leaves the attempt active.
