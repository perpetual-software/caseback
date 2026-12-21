# Caseback Teams · 0.15.0 design

Teams is opt-in. The [usage guide](../../README.md#coordinate-a-team-caseback-team)
explains how to launch a Lead and approve delegations.

## Start with one Lead

Press `Ctrl-E` in `n` → Auto or `a` to toggle Team mode for this launch. Show
the mode, Lead, strategy, agent cap and eligible providers before Enter.
Leave `Ctrl-T` for strategy, `Ctrl-G` for worktrees and `Ctrl-B` for tmux.
Keep the toggle out of handoffs and message composition. Ignore it in pasted
text. Test the key through a real tmux client on macOS and Linux.

Enter starts one routed Lead. Its brief explains local roles, provider
restrictions and how to delegate. The Lead decides whether another provider
would help. The user can still start a single session. Caseback runs no
planning model and leaves native subagents to the provider.

### Defaults

```toml
[teams]
enabled = false
max_agents = 4
max_depth = 1
cross_provider = true
approve_read_only = false
approve_writes = true
require_worktrees = true
```

Treat one level as a hard limit. Reject unsupported depth settings. Count
the Lead, live teammates and reserved launches against the cap. An idle
pane still occupies a slot while its teammate is alive. Reserve under a
per-team lock so simultaneous requests cannot claim the last slot twice.
Release reservations on denial, timeout or failure. Never hold the lock
while waiting for the dashboard or a teammate.

## Who can delegate

Generate an opaque random team ID and tag panes with `@caseback-team`.
Record the Lead's tmux server, pane, root PID, start time and session key
when identified. Keep the routing role in `@caseback-role`. Only the Lead
has no `@caseback-parent`. Every teammate, including a reviewer, names the
Lead as its parent.

For both `delegate` and `review`, require all of the following.

1. Resolve a unique live caller. Use the process ancestry path in
   `send.sender_of()`. Its environment-only fallback is insufficient to
   authorise a launch. For shared-server CLIs, require independent evidence
   linking the command to the Lead or refuse with an explanation.
2. Verify the caller against the recorded Lead and current tmux pane using
   the process, TTY and launch checks in `ask.py`. Reject ambiguous,
   replaced or stale sessions, missing tags and malformed parent values.
   A supplied team ID, role or `--from` cannot grant authority.
3. Recheck ownership, team settings, capacity and eligibility immediately
   before launch. Apply the same checks to any Caseback launch path used
   by a teammate, including direct `caseback ask`, so it cannot bypass depth
   or approval rules. Ordinary non-team sessions retain their existing behaviour.

These controls govern Caseback launches. Processes with access to the
same user account can run provider CLIs directly. Pane tags alone cannot
isolate mutually untrusted processes.

## Routing and approval

Use the original project's rules even when the working directory is a
worktree. Apply its allow list, role capabilities, exclusions and
`high_usage_percent` before scoring eligible providers with the selected
routing strategy. Preserve stricter read-only constraints inherited from the
Lead. Determine approval from the effective launch permissions, including
custom roles. Provider read-only modes retain their own limitations.

| Situation | Behaviour |
| --- | --- |
| Only Claude is allowed and Claude is Lead | Explain that the project permits only Claude and cross-provider delegation needs another provider. |
| A provider is at or above the usage threshold | Exclude it and name the limiting window. |
| A write requires a worktree outside a usable Git checkout | Refuse before approval or launch. Explain that a committed Git checkout is required. Read-only exploration, review and planning remain available. |
| An approval is required without an attached dashboard | Fail immediately and explain how to attach. An existing tmux server or stale dashboard pane is insufficient. |
| No eligible independent reviewer | Explain the exclusions. Never silently review with the authoring provider. |

When approval is required, the dashboard shows a pending request on the
team header. Show the role, provider, model, permissions, exact folder or
planned worktree and full scrollable prompt. Require a deliberate approve
or deny keystroke after displaying the request. Ignore pasted keys.

Bind approval to a single request and its exact launch details. A changed
provider, prompt, permissions or worktree requires a fresh decision. Expire
the request on timeout, loss of the approving dashboard or Lead exit.
Never create a worktree or launch a pane before approval. Only one
dashboard can consume the request. The caller waits for this decision
and launch acknowledgement, then continues while the teammate works.

## Commands and handback

All team subcommands support `--json` with a versioned response and
machine-readable errors. Member IDs are stable within the team, including
while a newly launched process is still acquiring its provider session ID.

```sh
caseback team delegate --role code --worktree "Implement webhooks"
caseback team status
caseback team result developer-1
caseback team result --wait --timeout 600 developer-1
caseback team review developer-1
```

- `delegate` returns a member ID and launch details. Reuse the existing
  messaging path for follow-ups, respecting `[send]` settings.
- `status` reports each member's role, provider, state and session key
  when known. Identify who needs user input and who is waiting for a result.
- `result` returns immediately with the current state, any input needed,
  worktree path, branch, base commit and available diff summary. Include
  the verified final reply only for the delegated turn. A later message,
  interim response or pane replacement must never become its answer.
- `result --wait` waits for that outcome, with a bounded timeout. A timeout
  returns exit code 124 and leaves the teammate and checkout intact.
- `review` starts a read-only peer in the developer's exact checkout. Verify
  the checkout still belongs to the team. Exclude the authoring provider
  and, when cross-provider mode is active, the Lead's provider. Report
  changes relative to the recorded base, including edits and untracked
  files. Never merge, commit or remove worktrees automatically.

## Dashboard, data and delivery

Group teammates under their Lead with role, provider, status, branch and
aggregate token counts. Keep individual navigation and messaging. Flag
active children when the Lead finishes a turn or exits. Distinguish an
idle Lead from a missing one. Leave surviving teammates visible and
require explicit confirmation to close them.

Keep operational state and explicitly shared notes private to the local
user under `~/.cache/caseback/teams/<id>/`. Separate them from optional
learning history. When learning is enabled, use only the opaque team ID
to connect usage records. Keep prompts, replies, notes, paths and raw
session IDs out of that database. Show token counts even when parallel
activity makes per-turn allowance estimates unreliable.

## Project boards in 0.16

A team still belongs to a live Lead. Its project board outlives that Lead and is keyed
by the resolved project folder. Each task stores its prompt, role and minimum permission
restrictions. Dependencies point only to earlier IDs, so a cycle cannot be created.
A verified reply satisfies a prerequisite. The Lead decides whether to proceed after
inspecting the result. No dependency automatically launches another teammate.

A launch reserves a team slot, then claims the task in a short SQLite transaction.
The claim checks the task and previous attempts against the snapshot used for planning.
A competing launch releases its reservation before requesting approval. Each attempt
points to a specific team and member. No board transaction spans approval or a wait.
A fresh Lead can reconcile previous attempts from their recorded teams without
inheriting approval. Retries go through the normal delegation checks again.

## Coordination ergonomics in 0.17

Explicit Team mode (`Ctrl-E`) now frames the Lead brief and `caseback-team` skill as
delegation-first: decompose independent workstreams early, launch parallel peers when
useful, and retain integration and verification on the Lead.

- **Slot lifecycle (`retire`).** Completed teammates still occupy slots while their live
  process/pane exists. `caseback team retire MEMBER_ID` stops a finished teammate pane
  (requiring `--force` for active teammates) and frees its capacity slot without removing
  its worktree or recorded reply. `team status` and the dashboard team header report
  slot usage (`X/Y slots`) and retirable/done counts.
- **Collective waiting and diagnostics (`wait`, `doctor`).** `caseback team wait --any`
  (or `--all`) returns as soon as a teammate finishes or needs input, avoiding sequential
  one-by-one polling. `caseback team doctor --json` checks config readability/sandbox
  barriers, tmux, attached dashboard, Lead verification, storage, worktree eligibility,
  capacity, and available teammates.
- **Accurate dry runs and configurable worktrees.** `--dry-run` verifies permanent Lead
  readiness and slot capacity before reporting success. Optional `[teams] worktree_root`
  places team worktrees under `<worktree_root>/<repo>/caseback-<token>` instead of sibling
  directories.
- **Read-only Claude Code completion.** Read-only delegated Claude Code teammates pass
  `--disallowedTools=ExitPlanMode` alongside `--permission-mode=plan` so reviewers and
  explorers return their findings cleanly instead of pausing on an interactive prompt to
  exit plan mode.
