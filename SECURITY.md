# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub:
[report a vulnerability](https://github.com/perpetual-software/caseback/security/advisories/new).
Don't open a public issue.

We aim to acknowledge a report within three working days and to agree a fix and disclosure
date with you. We'll credit you in the advisory unless you'd rather we didn't.

## Supported versions

Security fixes go into the latest release.

## What's in scope

caseback reads coding agents' local session files and transcripts. Those contain your prompts,
file paths and tool output. With tmux, it also moves panes, binds one key and starts agents'
own commands, and ends or restarts a session's process when you ask it to. With `caseback
send` turned on, it types messages into running sessions. A prompt from `a`, `H`,
`caseback ask` or a team launch goes to the agent on its command line, where, as for any program, other users
of the machine can see it with `ps`. Each provider receives its own task.

Teams stores operational state in `~/.cache/caseback/teams/<id>/`, even with learning off.
This can include checkout paths, session identifiers, approval prompts after a decision,
shared notes, errors and collected replies. The usage database's 30-day retention limit
and `caseback usage --clear` do not apply to these files. Project boards also retain task
prompts, permissions, dependencies, team and member IDs and failure reasons in
`${XDG_STATE_HOME:-~/.local/state}/caseback/boards/<folder-hash>/tasks.sqlite3`. A new
Lead launched in the same project folder can read this board. Keep both stores out of
bug reports.

`caseback remote` starts a read-only loopback server until stopped. Its printed
link contains a random token for that run. The browser removes the fragment
from the address bar and sends the token in an authorization header for
snapshot requests, though browser history or sync may still record the initial
URL until Remote stops (use a private tab to avoid that). Protect the link and
terminal scrollback. Anyone with the link and access to the listener can see
project folder names, provider and plan names, roles, session activity counts,
waiting reasons, state and report timestamps, task states and dependencies,
pending delegation permissions and cached usage. The demo uses fictional data.

The phone QR code contains the same secret as the link. Caseback draws it locally.
An SSH client or Tailscale Serve can forward the listener. Only use an SSH
forward you control or a dedicated private Serve address on your own machine.
`--tailscale` allows the single supplied HTTPS host in addition to the loopback
backend for that run. Caseback checks the address format but cannot verify its
ownership, routing or access rules. Forwarded identity headers never grant
access. Stop forwarding separately when you stop Remote.

`caseback remote --pair` adds an opt-in, single-use pairing code (40 bits, 2-minute
TTL, 5-attempt lockout) exchanged over `POST /api/pair` (strictly same-origin JSON)
for an `HttpOnly; SameSite=Strict` cookie (`__Host-caseback_remote` with `Secure; Path=/`
over HTTPS Tailscale Serve, or `caseback_remote` with `Path=/api/` on loopback HTTP).
Because browser cookies are scoped to a hostname rather than a port, loopback HTTP
pairing shares the cookie with other local servers on `127.0.0.1`; prefer `--tailscale`
for stronger HTTPS origin isolation. `/api/*` endpoints reject `Sec-Fetch-Site: same-site`
and `cross-site`. Caseback stores only per-device salted `blake2s` hashes under
`~/.local/state/caseback/remote-devices.json` (`0o700` dir, `0o600` file, opened with
`O_NOFOLLOW`, owner/mode verified, 30-day fixed expiry, capped at 32 devices) — never
the raw cookie secret. Run `caseback remote revoke <id | --all>` to invalidate
paired devices immediately, even while Remote is running. The Remote Service Worker
caches only static shell assets (never `/api/*` responses).

`caseback remote --control` is off by default and requires both `[send] enabled = true`
in `config.toml` and an authenticated paired device cookie (ephemeral `#token` links
remain read-only and `--demo` rejects `--control`). Enabling `--control` grants
interactive access to every currently paired device in `remote-devices.json`, so audit
paired devices with `caseback remote devices` and revoke unused ones with
`caseback remote revoke`. Disabling `[send] enabled` in `config.toml` downgrades live
snapshots back to read-only immediately. Only when `--control` and `[send] enabled` are
active for a paired device does Remote include session titles, models, git branches,
context usage, `waiting_on` text, last prompts, last actions, formatted latest replies,
recent tool-call event summaries (which may include commands or paths), relative/basename
edited file paths, stuck-loop warnings, and pending team approval details (cwd, worktree,
branch, and full untruncated prompt — truncated prompts disable remote approval) in
`/api/snapshot`, or accept `POST /api/send` (strictly same-origin JSON, pinned by per-run
session alias and process instance ID, delivered through `caseback send`'s tmux safety
checks without echoing unsent terminal prompt text) and `POST /api/approval` (strictly
same-origin JSON, requiring `[send] enabled`, `[teams] enabled`, a visible team, an
attached terminal dashboard for approvals, and a constant-time match against the reviewed
SHA-256 request fingerprint, recorded with `remote:<device-id>`).

We treat these as security bugs:

- caseback opening, copying or sending anything it shouldn't, for example the `*.key`
  credential files beside Claude Code's session files;
- caseback changing anything in an agent's folder, including by opening its SQLite
  databases in place (it reads Antigravity CLI's from a private copy), or leaving such a
  copy behind;
- Remote listening outside loopback, disclosing snapshots without the run token or
  a valid paired device cookie, disclosing replies/questions/prompts or accepting
  `POST /api/send` or `POST /api/approval` without explicit `--control` plus a paired
  device and `[send] enabled = true` (and `[teams] enabled = true` for approvals),
  or accepting any action that modifies a task board;
- caseback making any outbound network request (agents' own commands, such as `agy usage` and
  `claude auth status`, which
  caseback runs unless you pass `--no-usage-commands`, and `agy models` when you start an
  agy session or give `route` or `ask` a `--model`, are the agent's own requests);
- text from a transcript reaching the terminal as an escape sequence;
- an agent command, such as `caseback claude statusline`, writing anywhere other than its
  own cache folder (`~/.cache/caseback/<agent>/`), or the live view or `caseback ask` writing
  anywhere other than `~/.cache/caseback/live/` and `~/.cache/caseback/ask/` (a prompt too
  long to give tmux in one line, readable only by you, deleted by the session's shell once
  read, and any left unread deleted, once over an hour old, the next time one is written),
  opt-in usage history writing outside `~/.cache/caseback/usage/` or storing prompts,
  replies, notes, raw project paths or raw session IDs (only opaque 32-hex team IDs link
  delegation accounting),
  team state, pending approvals and shared notes writing outside
  `~/.cache/caseback/teams/<id>/` (private `0700` dirs and `0600` files),
  persistent task boards writing outside the state directory described above, or
  a task launch bypassing Lead verification, dependencies or current team policy,
  messaging writing anything except empty locks and opt-in private history in
  `~/.cache/caseback/send/` (the dashboard uses the same files),
  or anything writing `~/.config/caseback/config.toml`;
- installing a skill without `caseback send --install-skill` or `caseback team install-skill`,
  overwriting an existing skill or symlink, or writing outside the two documented personal
  skill locations during install.
- caseback running any command other than an adapter's own start, resume, restart, usage,
  plan lookup or model-list command (such as `agy usage --json`, `claude auth status --json`
  or `agy models`), the system tools the
  README lists (`ps`, `lsof`, `open` or `xdg-open`, `git`, `tmux`, and `cat`, `printf` and
  `rm` in a session's shell, for a staged prompt), git running anything
  git settings add (an external diff tool, text conversion, a file-system monitor, a
  hook or filter command), locking the original checkout's index or building a command from unchecked
  text in an agent's files, such as a conversation id, title, folder or model name;
- caseback creating a Git worktree outside `ask --worktree`, a launch with `Ctrl-G`
  enabled or a team launch configured to use a worktree, changing the original checkout's files or index during setup,
  or starting the task in the original folder when the worktree couldn't be created.
  Worktrees share repository metadata and do not sandbox the agent itself.
- caseback taking a lock an agent uses to mark a running conversation (Codex CLI's
  `thread-writer-locks`, Antigravity CLI's `presence`), which it may only see is held;
- caseback typing into a session outside `caseback send` or the `m` composer, typing anything
  while it's off (until config.toml has `[send] enabled = true`), into a session that
  isn't waiting for its next prompt (one at work, waiting on you, or with no conversation
  yet), into a pane where the session isn't the foreground program, into the session it
  runs in, or into any session when the words it was given match more than one; pressing
  Enter after the session has left its pane, or more than once for a message; a message
  going without its first line saying who it's from, or reaching the pane as anything but
  one paste and one Enter (a control character in it acting as a key, say); or the message
  going on a command line, where `ps` would show it;
- a session started read-only (by `caseback ask --read-only`, by `a`, `H`, `ask` or Teams with a
  read-only role, or by you with `codex --sandbox read-only` or `agy --mode plan`) coming
  back from `R` or `u` with more access than it had, or being reported read-only when it
  isn't. Read-only is each agent's own mode, which asks you before changing anything: that
  an agent writes once you approve it isn't a caseback bug. Claude Code's plan mode is one
  you can leave yourself; `R` restarts it in the mode it's in then;
- a role, agent or model caseback doesn't know, given to `route` or `ask`, being taken as
  some other one;
- caseback ending any process other than the one session you chose with `X` or `R` and
  confirmed with `y`, the idle sessions you confirmed with `D`, or the specific session
  `caseback ask --wait` itself just spawned (unless `--keep` is passed);
- a restart (`R`) replacing anything in a tmux pane other than the session you chose, after
  it ended, or caseback's own wrapper left waiting there;
- text from a session, or a folder's name, reaching tmux as a command, format or style
  (pane tags `@caseback-parent`, `@caseback-role` and `@caseback-team` accept only validated
  session keys, role names and opaque 32-hex team IDs, and a `#` in a folder is doubled);
- a teammate bypassing `max_depth = 1`, project provider restrictions, or write approval
  rules through `caseback team` or direct `caseback ask`, or an approval request creating a
  worktree or launching a pane before a deliberate dashboard approval bound to the exact
  launch details (or after dashboard detachment, timeout, or Lead exit). Team controls govern
  Caseback launches only; processes running under the same user account can still invoke
  provider CLIs directly, and pane tags alone cannot isolate mutually untrusted processes.
- an agent's reply, which `caseback ask --wait` or `caseback team result` prints, reaching the terminal as an escape
  sequence;
- `Ctrl-\` bound over a binding you made yourself, acting for a terminal other than the one
  you use caseback from, or left bound after caseback quits;
- caseback acting on a tmux server other than your own.

What a session does with a message `caseback send` gave it is up to that agent, with that
session's permissions: that an agent acts on a message another agent sent isn't a caseback
bug, nor is text left unsent in a session's prompt box going with a message when caseback
couldn't see it (it checks only the text left of the cursor on its line).

Plugin adapters are ordinary Python packages that you choose to install. They run with your
permissions, so install them only from sources you trust. Bugs in a third-party plugin
belong to that plugin's project.
