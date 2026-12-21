# Accessibility

caseback is a terminal program. We want it to work for everyone who runs coding agents,
including people who use a screen reader or magnification, or who can't tell some colours
apart. This page says what works today, what doesn't yet, and how to tell us about a
barrier.

## What works today

- **Keyboard only.** Everything is done with keys. With tmux you can also click caseback to
  come back to it, but `Ctrl-\` does the same, so no mouse is needed. The footer shows the
  main keys, and the README lists them all.
- **Colour is never the only signal.** Each session's state is shown as a word (WAITING,
  DONE, BUSY, WATCHING, IDLE, NEW, EXITED, or what caseback saw when it can't place it) and a
  symbol as well as a colour, and a waiting session says what
  it needs in words, such as "needs permission" or "asks you". Every gauge has its number
  beside it, for example `148k/200k` or `34%`.
- **Colour can be turned off** with `--no-color` or the `NO_COLOR` environment variable.
  Output sent to a pipe or file has no colour.
- **A sound cue.** `caseback --bell` rings the terminal bell when a session finishes its
  work or starts waiting for you, or when a usage limit that ran out resets.
- **Text output.** `caseback --once` prints one snapshot as plain text and exits, and
  `caseback --json` prints the same information as JSON. Both suit screen readers and
  other tools better than the live view.
- **Reduced motion and quiet redraws.** `--no-animation` (or the `REDUCED_MOTION`
  environment variable) replaces animated spinners with a static symbol. The screen is then
  redrawn only when a session or limit changes, when you press a key, and once a minute so
  times move on.
- **Dark and light terminal themes.** Primary text uses your terminal's own foreground colour,
  so cards stay readable on both dark and light themes; `--no-color` removes colour altogether.
- caseback uses your terminal's font and text size.
- **In-app key reference.** Press `?` (outside a box you're typing in) for a full list of
  keyboard shortcuts.
- **Usage history.** With learning enabled, `U` shows counts and estimates in words
  alongside usage graphs. `caseback usage --days 7` prints a weekly summary in the
  terminal. `caseback route --json` includes available estimates and sample counts.
- **Auto and the `a` and `H` boxes** name the strategy, mark the selected provider
  with `›` and bold text, and say when a role starts read-only. `caseback route` and
  `caseback ask --dry-run` print the recommendation as plain text.
  In `a`, `Ctrl-G` switches between the current folder and a
  new Git worktree. The prompt names the selected mode.

- **Teams** labels the Lead and teammates with text. `Ctrl-E` toggles Team mode in
  Auto or `a`. Press `A` to read a pending request, then `y` to approve or `n` to deny.
  `caseback team status` and `caseback team result` also support `--json`.
- **Remote** (`caseback remote`) uses semantic headings and buttons, respects your browser
  font size, updates rows in place across polls, keeps refresh timestamps out of the
  `role="status"` live region so screen readers announce only connection-state changes,
  provides labelled keyboard-accessible pairing, reconnect, session filter/search,
  team approval review, and opt-in `--control` message composer screens (preserving
  focus, drafts, collapsible sections, and search input across refreshes), and pauses
  polling in hidden tabs.

## Known limitations

- **The live view updates frequently.** With animations on, a busy session's spinner
  can update up to four times a second. Only changed rows are repainted during
  normal refreshes. If your screen reader struggles to follow these updates,
  try `--no-animation`, `--once` or `--json`. Press `Ctrl-L` for a full redraw.
- **Line-drawing and block characters** draw the gauges, the activity graph and the card
  borders. Screen readers may read them out as symbol names. The activity graph has no text
  version yet.
- **Working from one screen is visual.** Putting a session beside caseback splits the
  screen, and messages about other sessions appear briefly on tmux's status line, which
  screen readers may not announce. `--bell` still rings while you're in a session, through
  tmux, if your tmux settings let bells through (`bell-action`).
- **caseback moves into tmux by itself** when it starts outside tmux while tmux is running,
  which can be disorienting. `--here` keeps it in the terminal you started it from.
- **Which session another was started for** (`← review for …`, and the `⑂` rows) shows only
  in the live view, as it's read from tmux; `--once` and `--json` don't have it yet.
- **Accent colours are 256-colour values** chosen for contrast on most terminals, though on
  high-contrast themes `--no-color` may be easier to read.

## Reporting a barrier

[Open an issue](https://github.com/perpetual-software/caseback/issues/new/choose) and tell us
what you were trying to do and what got in the way. It helps to include your operating
system, terminal and any assistive technology you use. You don't need to tell us anything
about yourself beyond that.

We read every report and reply on the issue. If there's a workaround, we'll tell you while
we work on a fix.

## For contributors

- Don't carry meaning with colour alone. Pair it with a word, a symbol or a number.
- Keep every action on the keyboard, and add new keys to the footer or the README.
- Put new information in `--once` and `--json` too, not only in the live view.
- Give images in the documentation a text description, as the README's demo does.
