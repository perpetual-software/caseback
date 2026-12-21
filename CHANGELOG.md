# Changelog

All notable changes to caseback are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.18.0] - 2026-12-21

### Added

- Installable `caseback remote` PWA support for Android Chrome and iOS Safari
  (`/manifest.webmanifest`, packaged app icons, and a static-shell-only
  Service Worker that shows a reconnect screen when Remote is stopped without
  ever caching `/api/snapshot`).
- Opt-in one-time device pairing (`caseback remote --pair`) issuing an
  `HttpOnly; SameSite=Strict` cookie (with `Secure` over HTTPS) backed by
  per-device salted `blake2s` hashes under `~/.local/state/caseback/remote-devices.json`,
  plus `caseback remote devices` and `caseback remote revoke <id | --all>` with
  immediate live revocation.
- Opt-in interactive Remote sessions (`caseback remote --control`, requiring both
  `[send] enabled = true` and a paired device): shows session titles (with folder
  subtitles), model, git branch, context usage, what a session is waiting on,
  stuck-loop warnings, last prompt, safely rendered Markdown latest replies with
  one-tap copy, collapsible recent activity and relative edited file lists,
  draft-safe `POST /api/send` replies via `caseback send`, and fingerprint-bound
  Team write-delegation approval/denial (`POST /api/approval`). Default
  `caseback remote` and ephemeral `#token` links remain strictly read-only.
- Session filter chips (All / Needs you / Running / Idle) and live search bar on
  the Remote Sessions tab, preserving input focus and selection across refreshes.

### Fixed

- Deduplicated repeated unchanged status notices while `caseback team wait` polls
  active teammates.

## [0.17.0] - 2026-12-21

### Added

- `caseback remote` serves a read-only browser dashboard on loopback. Check
  sessions, saved team tasks, pending delegations and cached usage. Use
  `caseback remote --demo` to explore the view with fictional data.
- `caseback remote --phone` prints a QR code for an SSH local forward.
  Use `--tailscale URL` for a private Tailscale Serve address. Both keep
  the listener on loopback and require the private link for each run.
  Short labels distinguish sessions sharing a provider and project name.
- Teams coordination improvements: delegation-first Lead brief and updated
  `caseback-team` skill, `caseback team retire <member-id>`, `caseback team wait [--any|--all]`,
  `caseback team doctor`, slot usage and retirable counts in `caseback team status`
  and the dashboard header, optional `[teams] worktree_root`, accurate `--dry-run`
  capacity/readiness checks, and `--disallowedTools=ExitPlanMode` on read-only
  Claude Code teammates so they finish cleanly without prompting to edit.

## [0.16.1] - 2026-12-17

### Added

- Press `Ctrl-L` to redraw the dashboard if other terminal output obscures it.

### Fixed

- Caseback tracks each Codex sandbox request separately, so an unrelated
  command finishing no longer changes a waiting session to busy. It also
  recognises requests made through saved shell helpers.
- The dashboard shows status changes immediately. At the default refresh
  rate, it checks again before moving a card between busy and waiting.
- Spinner updates repaint only the rows that changed, reducing flicker.

## [0.16.0] - 2026-12-17

### Added

- Save a project task board with `caseback team task`. Add dependencies with
  `--after`, inspect attempts with `show`, and resume with a new Lead in the same
  folder. Press `B` on a team member to see progress and blockers.
- Retry failed tasks explicitly, or use `--wait --retries N` for up to three
  extra attempts on provider errors. Every attempt follows current team rules.

### Changed

- Caseback moves from Alpha to Beta on PyPI.

## [0.15.1] - 2026-12-15

### Fixed

- `caseback send --wait` asks for a direct answer and collects a verified final
  Claude Code reply even when background commands keep the session watching
  (including `caseback team result --wait`). Dashboard `m` messages keep passive
  reply recording without injecting the CLI wait hint. Caseback rejects circular
  sends between identified sessions sharing a cache, including with `--dry-run`,
  and sweeps stale unlocked wait locks after crashes.
- Opt-in message history shows queued sends, delivery, pending replies and interrupted
  waits. Message previews are saved only after delivery is confirmed.

## [0.15.0] - 2026-12-15

### Added

- **Caseback Teams** starts with one Lead. Enable `[teams]` with `enabled = true` in
  your config, then press `Ctrl-E` in `n` → Auto or `a` to preview the Lead and
  available teammates. Teams is off by default.
- The Lead can delegate work across providers, share notes and collect replies while
  continuing its own work. Use `caseback team status` and `caseback team result` to
  check progress. Add `--wait --timeout 600` to wait up to ten minutes (exit 124 on
  timeout). All team commands support `--json`.
- The dashboard groups each team, totals output tokens and highlights pending approvals
  and teammates still running after the Lead exits. Press `A` to inspect a request,
  then `y` or `n` to decide.
- By default, writes require approval and a separate Git worktree. Only the Lead can
  launch teammates. Project rules, usage limits and the team size cap apply.
- `caseback team review` starts an independent read-only review in the developer’s
  checkout. Results include the branch, base commit and diff summary. Caseback leaves
  merging and cleanup to you.
- With usage learning enabled, `U` and `caseback usage` show delegation by provider.
  Usage history links records by opaque team ID. A separate private team cache can
  contain prompts, notes and replies even when learning is off.

### Fixed

- Concurrent Caseback launches in the same repository now register Git worktrees
  one at a time, preventing intermittent checkout failures.

## [0.14.0] - 2026-12-14

### Added

- Press `Ctrl-T` in Auto, `a` or `H` to cycle through Balanced, Quality, Economy
  and Reset. Use `--strategy` with `route` and `ask` for the same choices.
- Set allowed and preferred providers and a strategy per folder in `config.toml`.
- Opt into local learning with `[routing]` and `learn = true`. Auto estimates
  remaining turns from observed usage and offers repeated choices with `Ctrl-Y`.
- Press `U` for 7 or 30 days of usage trends, or run `caseback usage`.
  `caseback usage --clear` deletes the history.

## [0.13.0] - 2026-12-14

### Added

- Choose Auto after picking a folder in `n`. Preview the provider and model, change
  the role or provider, then start one session with or without an initial task.
- Subscription labels in the usage header and JSON. Caseback detects Claude Code
  and Codex plans when available. Set a label, preferred model, effort and relative
  capacity per provider in `config.toml`.
- Press `m` to message the selected session and `M` to see optional local history.
  `caseback send --history` also reads the previews. `caseback send --install-skill`
  makes the command discoverable to Claude Code, Codex and Antigravity.

### Changed

- Routing limits the influence of usage reports older than 15 minutes. Manual
  provider choices stay selected when the rankings change.

### Fixed

- `send --list --json` reports whether sending is enabled. A session cannot appear
  ready when sending is off or the conversation is open in multiple processes.

## [0.12.0] - 2026-12-12

### Added

- `caseback ask --worktree` and `Ctrl-G` in the dashboard's `a` box start a task in its
  own Git worktree on a new branch from HEAD. The checkout survives the session.
  `--dry-run` previews the plan and `--json` reports the worktree path, branch,
  starting commit and source repository.

## [0.11.0] - 2026-12-12

### Added

- Session cards warn when live sessions have edited the same path within ten minutes.
  Expand a card for the list, or read `edit_overlaps` in `--json`.
- `caseback doctor` checks configuration, optional tools and local session readers.
- Concurrent `caseback send` calls share a per-session lock through delivery confirmation.
  Use `--queue` to wait for another sender.

### Fixed

- `send --wait` stops if another prompt supersedes the message before the reply is verified.
  It also ignores a previous reply with the same timestamp and no longer reports a
  progress update as the answer when a session exits mid-turn.
- `send` refuses delivery if another process resumes the conversation while it waits.
- Delivery confirmation respects the remaining `--timeout` and exits 124 on timeout.
- Routing accounts for every exhausted window when estimating when a provider can take work.

## [0.10.0] - 2026-12-12

Sessions can now message each other: an agent can pass something to the session that has
the context for it, rather than asking you to paste it across.

### Added

- `caseback send` types a message into a session that is already running, in its tmux
  pane, and with `--wait` prints its reply to that message. It is off until
  `~/.config/caseback/config.toml` has `[send] enabled = true`. A session is named by words
  from its title, folder or branch, or by its key; words that match more than one are
  refused, with the matches listed, and a message never goes to the session it's sent from.
  It types only into a session waiting for its next prompt, as the foreground program of
  its pane, with no key pressed there in the last 5 seconds and nothing typed and left
  unsent on its cursor's line; `--queue` waits until then. The message starts with a line
  saying which session sent it, is pasted as one piece and sent with Enter, and counts as
  sent once the session's own files show it. `--list` shows which sessions can take a
  message now, and why not; `--dry-run` shows what would be typed, and where. Exit codes:
  0, 1 when it can't be sent or no reply came, 2 for a request that can't be right, 124 on
  timeout, 130 when interrupted.
- Agents can use `caseback send` from their own shell. caseback names the sending session
  from its process tree or, for Codex, which runs commands from a shared server, from the
  `CODEX_THREAD_ID` it sets (adapters say which variable with `Agent.session_env`). Codex
  asks you to let it run `caseback send` outside its sandbox, which can't reach tmux.
- Adapters record when a reply was written, with `Activity.set_response(text, at)`, so
  `caseback send --wait` can tell the reply to its message from an earlier one.

### Fixed

- A prompt pasted into Claude Code over several lines is now read as the session's latest
  prompt. Claude Code 2.1.345 records such a paste inside `<pasted_content>` tags, which
  caseback took for text of Claude Code's own and skipped, so the card showed an older
  prompt.
- An API error in a Claude Code session is forgotten once a new prompt arrives. It was kept
  until the next reply, so `caseback ask` could blame a later turn that ended without one
  on the error from the turn before.

## [0.9.0] - 2026-12-10

caseback now decides where work goes, not just shows it: it starts each task on the provider
with the most usage left, has a different provider give a second opinion on a session's
work, and lets a script or another agent hand a task to any provider and wait for its reply.

### Added

- `caseback route` picks the provider and model for a task, by rules you can read: the room
  left in each provider's usage limits, the pace it's being used at, and the role's order of
  preference (`default`, `code`, `review`, `explore`, `plan`, or your own). It says why, what
  it skipped, how old a usage reading is if it's over 15 minutes, and when an idle session
  in the same folder still has a warm prompt cache.
  Optional settings go in `~/.config/caseback/config.toml` (`[routing]` and
  `[roles.<name>]`), which caseback reads and never writes; anything in it caseback can't
  use is reported, not silently ignored.
- `caseback ask` starts that session in a tmux window, with your prompt. With `--wait` it is
  a sub-agent for a script or another agent: it waits for the session's reply, prints it,
  and closes the session (`--keep` leaves it open; `--timeout`, default 1200 seconds, leaves
  it running). `--from` links it to the session it's for. `--dry-run` shows the pick and the
  command. A role, agent or model caseback doesn't know is refused rather than guessed at.
  While it waits, it says on stderr when the session is waiting on you, or hasn't started
  on the prompt after 20 seconds (an agent asking whether to trust a folder new to it). A
  turn that ends without a reply exits 1. Exit codes: 0, 1 when no provider can take it or
  no reply came, 2 for a request that can't be right, 124 on timeout, 130 when interrupted.
- In the live view, `a` asks with the best provider for the selected session's folder, with
  a live preview of the pick, `Tab` to change role and `↑` `↓` to pick another provider. `H`
  asks a different provider for a second opinion on the selected session, with a prompt
  naming its uncommitted changes or its recap. A session started this way says whose it is
  (`← review for …`), and the session it's for lists it.
- Sessions can start read-only, in each agent's own mode for it, which asks you before
  changing anything: Claude Code's plan mode, Codex's read-only sandbox, agy's plan mode.
  The `review`, `explore` and `plan` roles do by default (`--read-only` and
  `--no-read-only` decide instead). A read-only session stays read-only
  when `R` restarts it or `u` reopens it, including Codex and agy sessions you started
  read-only yourself; `u` won't reopen one it can't keep read-only. A read-only session's
  card says so, and `--json` has `read_only` for each session.
- Prompts can be up to 120 KB. One too long to give tmux in a single line is passed through
  a file only you can read in `~/.cache/caseback/ask/`, deleted once read. A larger prompt
  is refused, never cut short.
- For adapters: `start_with(prompt=..., read_only=...)` with `accepts_prompt` and
  `supports_read_only`, `read_only_args()`, `Session.read_only`, `Activity.last_response`
  and `last_error` (set with `Activity.set_response()`), and `clean_prompt()`,
  `prompt_too_large()` and `MAX_PROMPT_BYTES` in `caseback.agents.base`.

### Changed

- Pasting into `/`, the `n` and `r` lists, or the `a` and `H` box types the text, rather than
  each character acting as a key; a line break becomes a space. `Esc` ends a paste whose end
  never arrived.
- `caseback agents --help` says what it does, rather than printing the list.
- `--demo` has a Codex CLI agent too, so it shows all three agents caseback reads, and
  their limits side by side.
- The README covers routing, `caseback ask`, read-only sessions and what caseback runs for
  them, and its demo shows all three agents and `H` choosing between Codex CLI and
  Antigravity CLI by usage left. The adapter guide covers prompts and read-only starts.

### Fixed

- On Claude Code 2.1.341, a session in plan mode waiting for you to approve its plan showed
  as *needs permission*: Claude Code now records that request only once it's answered.
  caseback reads the plan it has just written instead, so the card says *plan to approve*
  with the plan's title again.
- A Codex session's last reply no longer includes what it said on the way to its answer,
  and one whose turn was stopped (a command it asked for declined, or Esc) has none.
- Sessions caseback starts in tmux get your `PATH`, so an agent installed with a version
  manager (nvm, say) starts even in a tmux server started from somewhere else.
- A folder with `#` in its name is started in as itself: tmux read the name as a format, so
  `notes#Work` started somewhere else.
- A process anywhere on the machine whose arguments weren't UTF-8 made every Codex and
  Antigravity CLI session disappear; a file name that wasn't UTF-8 could print an error over
  the live view.
- A time no clock can show, or a number JSON can't hold, in an agent's file (a reset time in
  milliseconds, say) no longer stops the live view, `--once` or `--json`.
- `Ctrl-Z` gives the terminal back as it was, and `fg` brings the live view back.
- An agent that couldn't be loaded (`-a` with a typo), or whose limits couldn't be read, no
  longer stops caseback keeping track of sessions for `u`.
- When `lsof` failed, a running Codex or agy session looked new, and `R` started a blank one
  instead of resuming it. An agy session whose summary wasn't written yet was restarted
  blank too.
- A Claude Code session file left by a crash or a reboot, whose process id another program
  now has, no longer shows as a running session.
- Claude Code sub-agents' output tokens were counted about twice.
- An interrupt (`[Request interrupted by user]`) or a compaction's summary no longer shows as
  your last prompt.
- `agy usage` that fails (logged out, offline) is no longer run again on every refresh, and
  `agy login`, `logout`, `update` and `plugin` no longer count as sessions.
- When starting a session from outside tmux moves caseback into tmux, it keeps the *done*
  marks it hadn't saved yet, and a pane waiting for a restart to finish there no longer
  stays open after the session in it ends.
- caseback reopened in tmux keeps your `PATH` and `XDG_CONFIG_HOME`.

## [0.8.0] - 2026-12-10

### Added

- With `--bell`, a fresh usage report showing capacity after an exhausted window resets
  rings the terminal bell and names the window in the footer.
- Codex CLI and Antigravity CLI show active sub-agents on session cards and in the
  same `--json` sub-agent list as Claude Code.

## [0.7.0] - 2026-12-10

### Added

- `D` closes every idle session you've seen (not ones marked *done*, nor the one beside
  caseback), after asking, and says how much memory they use.
- A session's details say what its folder has changed and not committed (files, lines
  added and removed, new files), and each edited file's lines, or that it's committed.
  caseback runs `git` for this only while details are open, without git's optional locks
  and without anything git settings could add to a diff, filters included.
- Claude Code sessions that aren't working say how long their prompt cache stays warm
  (`cache warm 42m`), from caseback's status line, and cards count compactions (`⇣2`),
  which the details view lists with the tokens before and after. `--json` has
  `compactions` and `cache_expires_at`.
- A busy session that has written nothing for 5 minutes, with no tool or sub-agent running,
  is marked *quiet*; one whose same call has failed three times in ten minutes says so.
  `--json` has each session's `last_written`.
- A usage limit being used faster than its window goes by says when it would run out at
  that pace, if that is well before it resets: `⚠ runs out ~Sun 18:48`.
- After a restart of the machine or of tmux, the live view says how many sessions it
  ended, and `u` opens each again in a tmux window of its own, in the same conversation.
  The live view keeps the sessions it saw running in `~/.cache/caseback/live/running.json`
  for this. Sessions that couldn't be reopened stay available for another try.
- Each running Claude Code sub-agent gets a row on its session's card: its kind, model,
  how full its own context is, its tool calls, how long it has run and what it was asked.
  `--json` has them as `subagents`.
- `caseback --watch` prints the sessions as JSON, then one JSON line for each change
  (started, ended, needs you, done, other status), for scripts.
- `caseback wait` waits until a session needs you or finishes (or `--for needs-you`,
  `done`, `idle`, `ended`), optionally only sessions some words match, prints it as a
  JSON line and exits; 124 after `--timeout`.
- *Done* marks are kept when caseback restarts, for sessions still idle
  (`~/.cache/caseback/live/done.json`).
- `Tab` goes to the next session that needs you: waiting, or done and not yet looked at.
- Coming back to caseback, from a session or another window, it says in one line who
  finished or started waiting while you were away.

### Changed

- Coming back to caseback from a session (`Ctrl-\`, a click, or `Ctrl-b d` with `--here`)
  keeps that session selected, rather than selecting the one that needs you most. The cards
  are still sorted afresh, whoever needs you most on top, and `g` goes there.
- `R` restarts a *watching* session (one that has finished its turn but left a command
  running), after saying that command stops and won't start again until you ask. A session
  that always keeps a watch running could never be restarted before. A busy session, or
  one whose sub-agents are working, is still refused.

### Fixed

- A Claude Code background agent whose report back didn't name its call kept its session
  *busy* for up to an hour. caseback now also reads the file Claude Code keeps for each
  sub-agent, which says when it has finished.
- A transcript rewritten and grown past where caseback had read, between two looks (as
  Claude Code can when it tidies one), is read again from the start, rather than from the
  middle of a record.
- A Claude Code session's context gauge measures against where Claude Code compacts it
  (400k on a 1M model by default), as `/context` and the status line do since Claude Code
  2.1.336, rather than against the whole window: a gauge at 40% could mean compaction was
  near. caseback works the point out from what the status line reports, once a session is
  a fifth of the way there. `--json` has it as `compacts_at`.
- `r` lists Codex conversations that Codex has compressed (`.jsonl.zst`, after a week
  untouched), when caseback runs on Python 3.14 or newer. Before, they dropped out of the
  list.
- A model name read from an agent's own files (Codex's model list, `agy models`, the model a
  Codex session was on) goes into the command that starts or restarts a session only if it
  looks like a model name.
- Documentation brought up to date with 0.6.0: where the context window's size comes from,
  how Codex sessions are matched when Codex's background server holds them, the `n` steps,
  and what caseback runs.
- The `?` key list fits an 80-column terminal again: four rows were cut off. `--help` no
  longer lists `X` under the keys that need tmux, and says `R` and `agy models` run commands.

## [0.6.0] - 2026-12-10

### Added

- Codex CLI support. caseback finds running `codex` sessions by the lock file each holds
  open (or the background server it started holds for it) and reads Codex's own files
  (`~/.codex`, or `$CODEX_HOME`): title, model, context window, tokens, the commands it ran,
  edited files, sub-agents, and your plan's 5-hour and weekly limits. A session shows as
  needing permission while its last step is a command asking to leave Codex's sandbox, which
  Codex doesn't write down, so this is a guess (the README says what it misses). `n` starts
  `codex`, and `r` and `R` use `codex resume`. Built against Codex 0.175.
- `R` restarts the selected session, after you confirm with `y`: caseback closes it as `X`
  does, then picks the same conversation up again in the same tmux pane, in the permission
  mode (Claude Code) or on the model (Codex) it was on. It won't restart a session that's
  working, warns if one is waiting for you, and refuses one whose conversation it can only
  guess.
- Sessions say when a newer version of their agent is installed: an agent updates itself,
  but the sessions already running keep the old version until restarted. Claude Code and
  Codex cards show the version waiting for them (`↑ 2.1.341`), and Antigravity CLI cards
  `↑ update`. The footer counts the ones `R` can restart. `--json` has it as
  `update_installed`.
- `n` asks which model to start a new session on (the agent's default, the ones it offers,
  or one you type), and, for Claude Code, what to name it (`--name`, which Claude Code shows
  and keeps). `Enter` skips both. Codex's models come from its own list, and Antigravity
  CLI's from `agy models`.
- For adapters: `restart_command()` and `restart_refused()`, `start_with()`, `models()`,
  `chooses_model` and `names_sessions`, `Session.update` and `ModelOption`. The lock-file
  session finder Antigravity CLI used is now shared as `caseback.agents.locked`.

### Changed

- CI installs tmux, so the tests that drive a real (throwaway) tmux server run there too.

## [0.5.0] - 2026-12-09

### Added

- `X` closes the selected session, after you confirm with `y` (the question says if it is
  working or waiting for you). Only a `y` pressed once the question is on screen counts, so a
  paste can't close anything. caseback asks its process to stop (SIGTERM) after checking it
  is still the process you were asked about; the conversation stays saved, so `r` brings it
  back. Its card goes when the process does. Claude Code sessions
  run by the desktop app or an IDE are left to that app. Adapters opt in with `close()`.
- Claude Code sessions show their real context window (200k or 1M) from the first reply,
  rather than 200k until they pass it. Claude Code tells only its status line, so this needs
  `caseback claude statusline` set up, as the usage limits do. Elsewhere the card guesses
  as before.

### Changed

- `n` browses folders like a file manager, starting in the folder caseback started in: `→`
  opens a folder, `←` goes up, `Enter` starts the session in the selected one, and typing
  narrows the list. Folders show by name, with when you last used them. `Ctrl-R` lists the
  folders you've used recently. Before, `n` listed every folder inside every one you'd
  used, which grew long.
- If caseback took your terminal into tmux, `q` takes it back out (detaches), so quitting
  leaves you in the terminal you started from, not in tmux. Sessions keep running there.
  Started inside tmux yourself, `q` just quits as before.
- Opening a session beside caseback no longer freezes both panes for 6 seconds. tmux
  doesn't draw a terminal's panes while it shows a status message, and caseback showed one
  on every jump. caseback's footer now says how to come back instead. Its other tmux
  messages (when a session needs you while you're in another) last 2 seconds, and typing
  clears them.
- caseback draws at once on starting, saying it's loading, rather than a blank screen
  until the first load ends (seconds, with long Claude Code conversations).
- Cards and the header no longer count errors. Most are normal work (a failing test while
  fixing it, a search that finds nothing, a permission you refused), so the number said
  little. Failed commands are still listed in the details (`Space`), and `--json` still has
  `errors`.
- A tmux pane caseback opened closes with its session when the session was asked to stop
  (`X`, or SIGHUP), rather than saying it ended with an error. After a crash or any other
  failure it still stays open so you can read why.

### Fixed

- `agy models`, a one-off command, no longer shows as a new session while it runs.

## [0.4.0] - 2026-12-09

Antigravity CLI support, and a screen that copes with more sessions and smaller panes.

### Added

- Google's Antigravity CLI (`agy`): running sessions with their state (busy, idle,
  watching, and waiting for you at a permission prompt or a question), what they've done,
  the model, tokens, turns and errors. `n` starts `agy` and `r` resumes its conversations
  (`agy --conversation`). With `--all`, agy conversations that ended in the last 24 hours
  are listed too.
- Antigravity CLI's 5-hour and weekly limits, per group of models. agy keeps them on
  Google's servers, so while an agy session runs caseback asks `agy usage --json` at most
  every 5 minutes, in the background. `--no-usage-commands` turns this off.
- With sessions from more than one agent on screen, each card names its agent on its top
  line, in a colour of its own; the header, usage limits and tmux notices name it too.
  `caseback --demo` shows two agents.
- `c` (or `--compact`) switches to 3-line cards, so more sessions fit.
- `/` filters sessions by title, folder, branch, agent or status.
- `?` lists every key.
- `--no-animation` (or the `REDUCED_MOTION` environment variable): no spinners, and the
  screen is redrawn only for news, a key press, or once a minute.
- Layouts for narrow panes (60 to 80 columns), such as a tmux split.
- `h` `l` and the arrow keys move between cards too. In the `n` and `r` lists, `Ctrl-N` and
  `Ctrl-P` move, `Ctrl-U` clears what you typed and `Ctrl-W` deletes a word.
- Cards show the git branch for agents that don't record it (agy), read from the folder's
  `.git/HEAD` on each refresh.
- For adapter authors: shared helpers in `caseback.agents.io` (reading a growing JSONL
  file, timestamps, the activity graph, cache files, the git branch).

### Changed

- `n` lists each folder once. With more than one agent, it asks which to start once you've
  picked the folder, the one you used last first; `Esc` there goes back to the folders.
  `r` says whose each conversation is.
- `PgUp` and `PgDn` move the selection a screen at a time, rather than only scrolling. The
  footer shows which session is selected (`3/7`).
- Cards sit in two columns from 160 columns wide (was 190).
- New colours: text uses your terminal's own colour, so cards read well on light themes too.
- The token line reads `Σ out 38k  cache: read 2.1M, write 150k  turns 1  avg 52s  last 52s`.
- Usage limits from several agents line up in columns.
- Sessions are read in the background, so keys never wait for a slow read.
- The context gauge guesses a 1M window for Gemini models (agy doesn't report it).
- The screen is redrawn at most once a second, or 4 times a second while a session is busy
  (was always 4).
- `--window` must be zero or more.
- When caseback reopens itself in tmux, it keeps `NO_COLOR`, `FORCE_COLOR`, `COLORTERM`,
  `XDG_CACHE_HOME`, `REDUCED_MOTION` and the variables its adapters name (such as
  `CLAUDE_CONFIG_DIR`).
- `check_agent()` checks more of an adapter: `env`, `recent`, `start_command` and
  `resume_command`. An adapter that passed before may now fail it.

### Fixed

- `caseback claude statusline` strips control characters from the model name, and honours
  `NO_COLOR`.
- `caseback agents` lists the other adapters when one fails to load.

## [0.3.0] - 2026-12-09

One screen to work from: jump into sessions, come back, and start new ones (with tmux).

### Added

- `Enter` jumps into the selected session. With caseback in a tmux window, the session's
  pane moves onto the right half, beside caseback; the next `Enter` swaps another one in.
  Click caseback or press `Ctrl-\` to come back, with the session that needs you most
  selected. Pressed on caseback, `Ctrl-\` widens the list to the full window, or splits it
  again. Outside tmux, `Enter` takes your terminal into the session's pane, zoomed.
- `n` starts a new session: in a folder you've used, one inside it (such as a repo), or any
  folder you type the path of (`Tab` opens a folder). `r` picks up a past conversation by its
  title (`claude --resume`). Each opens beside caseback. If the agent fails to start, its
  pane stays open so you can read why. With no sessions running, caseback says how to start
  one.
- When caseback is out of sight, tmux's status line says when another session needs you or
  finishes.
- Sessions with no tmux pane say *not in tmux* on their card. Without tmux installed,
  caseback says how to get it the first time you press `Enter`, `n` or `r`.
- A new state, *watching*: the session has finished its turn but left a command running in
  the background, such as a watch on CI, and wakes when it reports. Claude Code reports this
  as `shell`, which caseback used to show as "? shell". In `--json`, its `status` is `watching`.
- Running `caseback` after an upgrade restarts an older caseback running in tmux as the new
  one, in the same place.
- Windows that caseback moves sessions into are named after them.
- Adapters can say how to start and resume their agent's sessions (`start_command`,
  `resume_command`), list past conversations (`recent`), and name the environment variables
  a started session keeps (`env`). All are optional.

### Changed

- Plain `caseback`, started outside tmux while tmux is running, now opens in a tmux window
  of its own and takes your terminal there, or goes back to the one it's already running in.
  `--here` keeps the old behaviour.
- `Space` shows a session's details; `Enter` shows them only when there's no pane to jump to.
- Cards keep their order while you move between them. caseback re-sorts 20 seconds after
  your last key press, or when you come back from a session.
- A session that finishes while you're in it, or beside caseback, isn't marked *done*.

## [0.2.0] - 2026-12-09

Who needs you, and since when.

### Added

- Waiting sessions say what they need: permission for a tool call, an answer to a question,
  or a plan to approve. For Claude Code this comes from the `waitingFor` it records. A plan
  shows its title. Otherwise the card shows what the session did last, because Claude Code
  records the call it is asking about only once you have answered.
- The header counts the sessions that need you and shows the longest wait, and waiting
  sessions are sorted longest wait first.
- In the live view, a session that finishes its work is marked *done* until you select it,
  open it, or press `x` to clear every mark.
- A Claude Code session whose turn has ended while its background sub-agents are still
  working shows as busy, not idle, with the agents counted as "in the background".
- `--json` adds `waiting_for` to each session and `background_agents` to its activity.

### Fixed

- The footer is cut to fit narrow terminals instead of wrapping.

## [0.1.1] - 2026-12-08

### Added

- An accessibility statement (`ACCESSIBILITY.md`): what works with screen readers and
  without colour, and what doesn't yet.

### Fixed

- The README's links and demo animation now work on the PyPI project page, not only on
  GitHub.

## [0.1.0] - 2026-12-08

First release.

### Added

- Live terminal view of every running coding-agent session: state, context gauge, activity
  sparkline, last prompt, current action, recap, tool and error counts, edited files and
  token totals.
- Claude Code support.
- Sessions waiting on the user are flagged and sorted first.
- Usage limits in the header. For Claude Code, the 5-hour and weekly plan limits are fed by
  `caseback claude statusline`.
- Agent adapters: one interface (`caseback.agents.base.Agent`) for every agent. Adapters
  can be built in or installed as plugins through the `caseback.agents` entry point.
  `caseback agents` lists them, and `--agent` picks which to watch. A failing adapter is
  reported without stopping the others.
- `check_agent()`, the contract every adapter must pass, for adapter authors.
- `--once` and `--json` snapshots, and a `--demo` mode with made-up sessions.
- Keyboard navigation, a details view, and opening a session's folder.

[Unreleased]: https://github.com/perpetual-software/caseback/compare/v0.18.0...HEAD
[0.18.0]: https://github.com/perpetual-software/caseback/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/perpetual-software/caseback/compare/v0.16.1...v0.17.0
[0.16.1]: https://github.com/perpetual-software/caseback/compare/v0.16.0...v0.16.1
[0.16.0]: https://github.com/perpetual-software/caseback/compare/v0.15.1...v0.16.0
[0.15.1]: https://github.com/perpetual-software/caseback/compare/v0.15.0...v0.15.1
[0.15.0]: https://github.com/perpetual-software/caseback/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/perpetual-software/caseback/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/perpetual-software/caseback/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/perpetual-software/caseback/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/perpetual-software/caseback/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/perpetual-software/caseback/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/perpetual-software/caseback/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/perpetual-software/caseback/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/perpetual-software/caseback/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/perpetual-software/caseback/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/perpetual-software/caseback/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/perpetual-software/caseback/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/perpetual-software/caseback/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/perpetual-software/caseback/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/perpetual-software/caseback/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/perpetual-software/caseback/releases/tag/v0.1.0
