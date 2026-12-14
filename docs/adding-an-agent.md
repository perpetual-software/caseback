# Adding an agent

caseback reads each coding agent through an **adapter**: a small class that knows where
one agent keeps its state and turns it into caseback's own types. Optionally, it also says
how to start or resume a session, so `n` and `r` in caseback can offer your agent. The
dashboard, the JSON output and the tests know nothing about any particular agent, so a new
agent needs only a new adapter.

Three adapters ship with caseback to learn from: `caseback/agents/claude` reads the file
Claude Code keeps per running session, and JSONL transcripts; `caseback/agents/codex` finds
running sessions by the lock files their conversations hold, and reads JSONL rollouts; and
`caseback/agents/antigravity` finds sessions the same way and reads SQLite databases (from a
copy, so the agent's folder is never touched). Shared helpers for incremental JSONL tailing,
ISO timestamps, sparkline pruning and atomic XDG caches live in `caseback.agents.io`, and
the lock-holder finder in `caseback.agents.locked`. Good candidates for new adapters are
agents that keep their conversations on disk.

> **The adapter interface is new and may change before caseback 1.0.** If you are writing
> an adapter, please open an issue so we can keep it working through any changes.

## How it fits together

```
  agent's files on disk           adapter                         everything else
 ──────────────────────    ─────────────────────────    ──────────────────────────────────
  ~/.claude/sessions/  ──▶  caseback.agents.claude    ─┐
  ~/.claude/projects/       ClaudeCode(Agent)          │   gather()      view / live / --json
                                                       ├──▶ Snapshot ──▶  (agent-neutral)
  ~/.youragent/...     ──▶  your adapter              ─┘   sessions,
                            YourAgent(Agent)                limits, problems
```

- **`caseback.model`** holds the agent-neutral types: `Session`, `Activity`, `Status`,
  `UsageLimits`, `Snapshot`, `Conversation` for past conversations, and `ModelOption` for
  models a session can start on.
- **`caseback.agents.base.Agent`** is the interface.
- **`caseback.agents.registry`** finds adapters: the built-in ones, and plugins declared
  through Python entry points.
- **`caseback.collect.gather`** asks every adapter for its sessions. If one adapter raises,
  the dashboard shows the error and the other agents still appear.

## Write the adapter

Implement `available()` and `sessions()`. The rest is optional: `usage_limits()`,
`commands()`, `close()`, and, to start, resume and restart sessions from caseback,
`start_command()`, `start_with()`, `models()`, `resume_command()`, `restart_command()`,
`recent()` and `env` (see [below](#starting-and-resuming-sessions-optional)).

```python
from pathlib import Path

from caseback.agents.base import Agent, AgentOptions
from caseback.agents.process import pid_alive
from caseback.model import Activity, Session, Status


class ExampleAgent(Agent):
    id = "example"  # lowercase; used in `caseback --agent example` and in JSON
    name = "Example Agent"  # shown to people

    def __init__(self, options: AgentOptions | None = None, *, root: Path | None = None):
        super().__init__(options)
        self.root = root or Path.home() / ".example-agent"

    def available(self) -> bool:
        # Cheap check: has this agent been used on this machine?
        return self.root.is_dir()

    def sessions(self, now: float) -> list[Session]:
        # Called every refresh. Read what you need, skip what you don't understand,
        # and never raise because of an odd file.
        found = []
        for pid_file in sorted(self.root.glob("*.pid")):
            try:
                pid = int(pid_file.read_text())
            except (OSError, ValueError):
                continue
            alive = pid_alive(pid)
            if not alive and not self.options.include_exited:
                continue
            found.append(
                Session(
                    agent=self.id,
                    agent_name=self.name,
                    session_id=pid_file.stem,
                    pid=pid,
                    cwd=str(self.root),
                    status=Status.BUSY if alive else Status.EXITED,
                    raw_status="running" if alive else "gone",
                    alive=alive,
                    started_at=pid_file.stat().st_mtime,
                    status_since=pid_file.stat().st_mtime,
                    activity=Activity(model="example-1"),
                )
            )
        return found
```

caseback calls `sessions()` and `usage_limits()` from a background thread, one call at a
time, and draws from a copy of what they return, so you can keep updating the objects you
hand out. The methods for starting, resuming, restarting and closing sessions (`recent()`,
`start_command()`, `start_with()`, `models()`, `resume_command()`, `restart_command()`,
`restart_refused()`, `close()`) run on the main thread and can overlap with those calls, so
keep them free of shared state you change, or guard it.

Fill in as much of `Activity` as the agent records: last prompt, current action, tool
calls, edited files, tokens, context size. Anything you leave at its default is left off
the card. Set `context_window` only if the agent reports its model's window; left at 0,
the card guesses one and `--json` shows `null`. Leave `git_branch` empty if the agent
doesn't record it, and caseback reads it from the session's folder. When a session waits on the user, set `Session.waiting_for` to say why
(`WaitReason.PERMISSION`, `QUESTION`, `PLAN` or `INPUT`) and put the call or question in
`Activity.waiting_on`. If the agent's turn has ended but its sub-agents carry on in the
background, report `Status.BUSY` and count them in `Activity.background_agents`. Record
the agent's latest reply with `Activity.set_response(text, at)`, where `at` is when the
agent wrote it (from its own record), and an API error on its latest turn in
`Activity.last_error`: `caseback ask --wait` prints them. `caseback send` finds a message
in `last_prompt` (record the prompt as the user gave it, with `last_prompt_at` from the
agent's record), and with `--wait` takes a reply as an answer to it only if its `at` is no
earlier than that. `send` types only when the line the cursor is on shows nothing left of
it but `❯`, `›` or `>`, the marks Claude Code, Codex and agy show at an empty prompt; an
agent with another mark is held back. If the agent runs a session's commands from a process
that isn't the session's own (Codex runs them from a shared server), set `session_env` to
the variable it gives each command holding the session's id, so `send` can say which
session a message is from. If the
agent has account-wide limits, return them from `usage_limits()` (with optional `plan`
set on `UsageLimits`, or implement `subscription_plan(background=...)` when plan lookup
is separate; never block a live refresh when `background=True`). If it
needs its own command, for example a hook the agent calls, return it from `commands()`.
Users run it as `caseback <id> <command>`.

### When the agent doesn't record running sessions

Claude Code keeps a file for each running process, with its pid and state. Many agents
only write the conversation. For those, the adapter decides what counts as live:

- **Running or not.** Look for the agent's processes (the pid and working folder can tie
  a process to a conversation), or treat a conversation updated in the last few minutes
  as live. If the agent holds a lock file open per running conversation, as Codex CLI and
  Antigravity CLI do, `caseback.agents.locked.find()` lists its interactive processes (by
  program name, leaving out one-off commands you name) with their folder, parent and the
  locks they hold, using `/proc` on Linux and one `lsof` call elsewhere. When those couldn't
  be read (`lsof` failed), a process has `read=False`: holding no lock then means nothing,
  so report its conversation as unknown (`Status.OTHER`), never as a new one, or `R` would
  start it afresh. Never take such a lock yourself: the agent would think its conversation
  was open elsewhere. Leave `pid` at 0 if you can't find it, but report it if you can: caseback finds
  a session's tmux pane through its process, so without a pid `Enter` can't jump to it.
- **State.** Infer it from the conversation's end. A pending tool call means `WAITING`, a
  reply still streaming means `BUSY`, and a finished reply means `IDLE`. Put a short note
  of what you inferred in `raw_status`.
- **History.** Agents often keep weeks of old conversations. Return only live sessions,
  plus recently finished ones when `options.include_exited` is set.

### Starting and resuming sessions (optional)

These methods let people start your agent from caseback with `n` and `r`. Leave them out
and those keys simply don't offer your agent.

- **`start_command(cwd)`** returns the command that starts a new session, such as
  `["example-agent"]`. caseback runs it in a new tmux pane in `cwd`, and types into it
  only for `caseback send`.
- **`start_with(cwd, model=..., name=...)`** (optional) starts a session on a model, with a
  name. Set `chooses_model` and `names_sessions` on your class to say which you honour, and
  `n` asks for them. **`models()`** lists the models to offer (`ModelOption`s), best first;
  the agent's default and anything typed are always offered too. It's called while `n` is
  open, so return at once, finding a slow list in the background. caseback leaves out any
  model id that doesn't look like one, since it goes into a command. Only ask for a name
  your agent keeps itself: caseback doesn't keep names of its own.
- **`start_with(..., prompt=..., read_only=...)`** is also how Auto, `a`, `H` and
  `caseback ask` start your agent. Set `effort_option` (e.g. `"--effort={effort}"`) if
  your CLI takes a single option immediately after the executable for configured effort.
  Set `accepts_prompt` if you can pass `prompt` as the session's first
  message, in an interactive session (put it after `--`, or whatever ends your agent's
  options, so a prompt starting with `-` isn't read as one). Set `supports_read_only` if
  `read_only=True` starts a session that asks before changing anything (a plan mode or a
  read-only sandbox), and return those options from **`read_only_args()`** too, so `u` can
  reopen it read-only. Pass the prompt through `clean_prompt()` (from
  `caseback.agents.base`), as the built-in adapters do; caseback refuses one over
  `MAX_PROMPT_BYTES` before starting it. The `a` box calls `start_with()` on every redraw
  to preview the command, so build it without reading files or running anything. Return
  `None` for a combination you can't start, and caseback picks another agent. Record only
  the agent's final answer with `set_response()`, not what it says on the way, and set
  `last_error` when a turn is stopped before it replies: `caseback ask --wait` returns
  them.
- **`recent(limit)`** returns past conversations as `Conversation`s (from `caseback.model`),
  most recent first.
  Read as little as you can: the Claude Code adapter reads only the start and end of each
  transcript. Use the same `session_id` the session has while it runs, so running ones
  can be left out.
- **`resume_command(conversation)`** returns the command that picks one up again, run in
  its `cwd`. Return `None` for anything you can't vouch for. Never build a command from
  unchecked text in the agent's files.

Set `env` to the names of environment variables your agent reads its settings from (Claude
Code's is `CLAUDE_CONFIG_DIR`), so a session started from caseback sees the same ones.

### Closing sessions (optional)

**`close(session)`** ends one of your agent's running sessions when the user presses `X`
and confirms. Call `caseback.agents.process.end(pid, program=..., started_at=...)`: it
asks the process to stop (SIGTERM) only if it is still the agent's own program and started
when the session did, since pids get reused. Return `None` once asked, or a short reason
the user will see. It runs on the main thread, so return quickly; don't raise (caseback
reports an exception as a failure, but your reason will be clearer). Refuse sessions another app runs and would want to end itself. Leave
`close` out and `X` says caseback can't close your agent's sessions.

### Restarting sessions and updates (optional)

`R` restarts a session in its tmux pane: caseback closes it with `close()`, then runs
**`restart_command(session)`** there. By default that's `resume_command()` for the session's
conversation, so an adapter with `close()` and `resume_command()` gets `R` for free.
Override it if your agent restarts some other way, or return `None` to refuse;
if you set **`Session.read_only`** for a session started read-only, add `read_only_args()`
to its restart command, since the default doesn't;
**`restart_refused(session)`** can then say why, in a few words. Refuse unless you're sure
which conversation the session is on: a wrong guess closes one conversation and opens
another in its place.

Set **`Session.update`** in `sessions()` when a newer version of your agent is installed
than the one a session runs: the newer version (`"2.1.341"`), or `"newer"` if you can only
tell that the program changed. The card shows it, and `R` offers to restart onto it.
`caseback.agents.process.replaced_since(program, started_at)` is true if the program on
`PATH` was replaced after the session started. Find out cheaply and cache it: never run the
agent to ask its version.

### Rules that keep the dashboard reliable

- **Never raise for bad input.** Agents change their file formats without warning. Skip
  what you don't recognise.
- **Be cheap.** `sessions()` runs every 2 seconds. Cache parsed files and read only what
  has changed. The Claude Code adapter reads each transcript once, then only the bytes
  appended since.
- **Read only.** Don't write to the agent's files. Don't open credentials. Make no network
  requests. Never type into a session: to start or resume one, return a command and let
  caseback run it.
- **Read command lines with care.** `ps` gives a process's arguments joined by spaces, so a
  prompt's words look like options once split. Read options only up to the first argument
  that takes the prompt (or `--`), and never take a prompt's word for a subcommand.
- **Map states honestly.** Use `Status.WAITING` only when the session really needs the
  user. Use `Status.WATCHING` for a session that has finished its turn but will wake when a
  command it left running reports. Use `Status.OTHER`, with `raw_status` set, for a state you
  can't place.

## Check it against the contract

`check_agent` runs the checks every adapter must pass, using only the public interface:

```python
from caseback.agents.contract import check_agent

assert check_agent(ExampleAgent(root=Path("/tmp/nothing-here"))) == []
```

Also write tests from hand-made fixture files, as `tests/test_claude_*.py` and
`tests/test_codex.py` do. Never copy
real session files into a repository: they hold prompts, paths and account ids.

## Ship it

**In caseback itself.** Put the adapter in `src/caseback/agents/<id>/`, add it to `BUILT_IN`
in `src/caseback/agents/registry.py`, add its tests, and add a line to the README's
supported-agents table. Please open an issue first so we can agree the approach.

**As a separate package.** Declare an entry point, and caseback finds the adapter once the
package is installed:

```toml
[project.entry-points."caseback.agents"]
example = "caseback_example:ExampleAgent"
```

`caseback agents` lists every adapter it found and whether its agent is on this machine.
A plugin that fails to load is reported there and in the dashboard. It never stops
caseback starting.
