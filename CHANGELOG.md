# Changelog

All notable changes to caseback are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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

[Unreleased]: https://github.com/perpetual-software/caseback/compare/v0.8.0...HEAD
[0.8.0]: https://github.com/perpetual-software/caseback/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/perpetual-software/caseback/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/perpetual-software/caseback/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/perpetual-software/caseback/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/perpetual-software/caseback/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/perpetual-software/caseback/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/perpetual-software/caseback/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/perpetual-software/caseback/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/perpetual-software/caseback/releases/tag/v0.1.0
