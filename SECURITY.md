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
own commands, and ends or restarts a session's process when you ask it to. We treat these as security
bugs:

- caseback opening, copying or sending anything it shouldn't, for example the `*.key`
  credential files beside Claude Code's session files;
- caseback changing anything in an agent's folder, including by opening its SQLite
  databases in place (it reads Antigravity CLI's from a private copy), or leaving such a
  copy behind;
- caseback making any network request (agents' own commands, such as `agy usage`, which
  caseback runs unless you pass `--no-usage-commands`, and `agy models` when you start an
  agy session, are the agent's own requests);
- text from a transcript reaching the terminal as an escape sequence;
- an agent command, such as `caseback claude statusline`, writing anywhere other than its
  own cache folder (`~/.cache/caseback/<agent>/`), or the live view writing anywhere other
  than `~/.cache/caseback/live/`;
- caseback running any command other than an adapter's own start, resume, restart, usage
  or model-list command (such as `agy usage --json` or `agy models`), the system tools the
  README lists (`ps`, `lsof`, `open` or `xdg-open`, `git`, `tmux`), git running anything
  git settings add (an external diff tool, text conversion, a file-system monitor, a
  filter's clean or process command) or taking its index lock for caseback, or building one from unchecked
  text in an agent's files, such as a conversation id, title, folder or model name;
- caseback taking a lock an agent uses to mark a running conversation (Codex CLI's
  `thread-writer-locks`, Antigravity CLI's `presence`), which it may only see is held;
- caseback typing into a session;
- caseback ending any process other than the one session you chose with `X` or `R` and
  confirmed with `y`, or ending one without that confirmation;
- a restart (`R`) replacing anything in a tmux pane other than the session you chose, after
  it ended, or caseback's own wrapper left waiting there;
- text from a session reaching tmux as a command, format or style;
- `Ctrl-\` bound over a binding you made yourself, acting for a terminal other than the one
  you use caseback from, or left bound after caseback quits;
- caseback acting on a tmux server other than your own.

Plugin adapters are ordinary Python packages that you choose to install. They run with your
permissions, so install them only from sources you trust. Bugs in a third-party plugin
belong to that plugin's project.
