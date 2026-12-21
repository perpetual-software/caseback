# Contributing to caseback

Thanks for helping. Bug reports, fixes and small improvements are all welcome. For anything
bigger, such as a new view or support for another coding agent, please open an issue first so
we can agree the approach before you put the time in.

Everyone taking part agrees to follow our [code of conduct](CODE_OF_CONDUCT.md).

caseback is provider agnostic. Aim to give people the same capabilities across supported
agents, with the same keys, status meanings and JSON fields. When designing a feature,
check what each agent exposes and map equivalent behavior into the shared model. If an
agent exposes only part of a capability, show the verified information and document the gap.

## Set up

You need [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/perpetual-software/caseback
cd caseback
uv sync
uv run caseback --demo
```

## Check your change

CI runs these on Linux with Python 3.11 to 3.15, and on macOS with 3.11 and 3.15:

```sh
uv run pytest            # tests
uv run ruff format .     # formatting
uv run ruff check .      # lint
uv run mypy              # types (strict)
```

The tests include a snapshot of the demo screen in `tests/snapshots/`. If you change how
something is drawn on purpose, update it with `UPDATE_SNAPSHOTS=1 uv run pytest` and check
the diff. If the change shows on screen, regenerate the images too. They are all made from
`--demo`, never from real sessions:

```sh
uv run python scripts/screenshot.py   # docs/screenshot.svg (static)
uv run python scripts/demo_gif.py     # docs/demo.gif (README demo; needs Google Chrome)
scripts/social_card.sh                # docs/social/card.png (GitHub social preview)
```

## How the code is laid out

```
src/caseback/
  model.py           Session, Activity, UsageLimits, Snapshot: the agent-neutral types
  agents/
    base.py          Agent: the interface every adapter implements
    registry.py      finds adapters: built-in, and plugins via entry points
    contract.py      check_agent(): the checks every adapter must pass
    process.py       helpers for checking on an agent's process, and the version installed
    locked.py        finds sessions by the lock file each holds open (Codex, Antigravity)
    io.py            helpers adapters share: JSONL tailing, timestamps, cache files, git branch
    claude/          the Claude Code adapter (sessions, transcripts, limits, status line)
    codex/           the Codex CLI adapter (lock holders, rollout files, limits, models)
    antigravity/     the Antigravity CLI adapter (SQLite copies, processes, transcripts, usage, models)
  collect.py         gathers one Snapshot from every agent, isolating failures
  export.py          the --json format
  events.py          the changes --watch and wait report (started, needs-you, done, ...)
  restore.py         the sessions a restart ended, for u
  gitdiff.py         what a session's folder hasn't committed, for its details
  config.py          reads routing, project, provider, role and messaging settings
  route.py           picks a provider and model for Auto, route, ask, a and H
  learning.py        observes usage changes and keeps opt-in local history
  usage.py           summarises usage history for U and caseback usage
  teams.py           checks Lead identity, coordinates approvals and collects team results
  tasks.py           persists project boards, task dependencies and attempts across Leads
  remote/            opt-in read-only loopback browser dashboard, data allow-list and terminal QR
  send.py            delivers a message to a running session and checks for a reply
  messaging.py       handles optional message history and skill installation
  ask.py             caseback ask --wait: finds the session it started, waits, reads its reply
  worktrees.py       planning and creating Git worktrees for ask and a
  launch.py          what n and r offer: folders, agents, models, names and past conversations
  ui/text.py         terminal width, safe text, styled segments
  ui/theme.py        colours and symbols
  ui/view.py         cards and header; pure functions of a Snapshot
  ui/live.py         the interactive loop: keys, the picker, jumping and starting
  ui/messages.py     the message composer, delivery worker and history view
  ui/tmux.py         everything caseback asks tmux to do
  demo.py            a made-up agent for --demo, the screenshot and tests
  cli.py             command line
```

A few rules keep it maintainable:

- **No runtime dependencies.** caseback is standard library only. Dev tools are fine.
- **Agent knowledge stays in its adapter.** Nothing outside `agents/<id>/` reads an
  agent's files or knows its formats. Views, the CLI and the JSON output see only the types
  in `model.py`. To support another agent, add an adapter
  ([adding an agent](docs/adding-an-agent.md)). Don't add special cases elsewhere. The
  exceptions are names, not formats: `route.py` knows which agent the built-in model
  aliases (`opus`, `gpt-5`, ...) belong to, and the default role preferences name the
  built-in agents.
- **Never touch your real tmux server in tests.** Most tests use a fake one. The few that
  need real tmux start a throwaway server of their own (the `real_tmux` fixture, in a short
  temporary folder), and the test setup points `TMUX_TMPDIR` at an empty folder. To try tmux behaviour by hand, start a throwaway
  server: `env -u TMUX TMUX_TMPDIR=$(mktemp -d) tmux`, and run caseback inside it.
- **Never fail on odd input.** Agents' files are undocumented and change. Skip what you
  don't recognise.
- **Hand-written fixtures only.** Don't copy real transcripts into tests or issues. They hold
  prompts, paths and account ids.
- **Everything on screen goes through `Painter`**, which strips control characters and keeps
  the layout aligned with wide characters.
- **Don't carry meaning with colour alone.** Pair it with a word, symbol or number, and put
  new information in `--once` and `--json` too. See [ACCESSIBILITY.md](ACCESSIBILITY.md).

## Send a change

1. Fork, branch from `main`, and keep the change focused.
2. Add or update tests.
3. Add a line under "Unreleased" in `CHANGELOG.md` if users will notice the change.
4. Open a pull request. CI must pass. Pull requests are squash-merged, so the PR title becomes
   the commit message: write it as a short sentence saying what changes.

## Releases

1. Bump `__version__` in `src/caseback/__init__.py`. Move the changelog entries
   under `## [X.Y.Z] - YYYY-MM-DD` and update both comparison links.
2. Refresh the demo assets above if needed. Check the README, run the local checks
   and open a release PR. Verify the package builds and installs in a clean environment.
3. Squash-merge after CI passes. Verify the merged commit on `main` and its checks,
   then tag that commit `vX.Y.Z` and push only that tag.

The Release workflow runs three jobs.

1. **Build** checks the tag matches the version and builds the wheel and source distribution.
2. **Publish to PyPI** waits for approval of the `pypi` environment and publishes with
   Trusted Publishing and signed PEP 740 attestations.
3. **GitHub release** attaches the same files and uses that version's changelog as its notes.

Verify the release notes, tag target and file hashes on GitHub and PyPI. When the
social card changes, upload `docs/social/card.png` in the repository's social preview settings.

Releases are immutable: once published, a release's files and tag can't be changed, and
`v*` tags can't be moved or deleted, even by admins. If a tag or release is wrong, fix it
in a new version rather than reusing the number.
