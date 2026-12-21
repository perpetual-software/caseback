# caseback

**A see-through caseback for your coding agents.**

[![CI](https://github.com/perpetual-software/caseback/actions/workflows/ci.yml/badge.svg)](https://github.com/perpetual-software/caseback/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/caseback?color=6366F1)](https://pypi.org/project/caseback/)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-6366F1)
![No dependencies](https://img.shields.io/badge/dependencies-none-6366F1)
[![MIT licence](https://img.shields.io/badge/licence-MIT-6366F1)][licence]

caseback is where you run your coding agents from. It shows every Claude Code, Codex CLI and
Antigravity CLI session on your machine in one live terminal view, takes you into whichever
one needs you, and helps you choose where to start the next one. Auto weighs your model
preferences and available usage. Any session can get a second opinion from another provider.

- **See everything.** Which session needs you and since when, what each is doing, how full
  its context is, and how much of each plan's usage is left, with a warning when one will run
  out before it resets ([what it shows](#what-it-shows)).
- **Work from one screen.** With tmux, `Enter` puts a session beside caseback and you're in
  it; `Ctrl-\` brings you back. Start, resume, restart and reopen sessions without leaving it
  ([work from one screen](#work-from-one-screen-tmux)).
- **Use every plan you pay for.** Choose Auto in `n` to preview a provider and model.
  Press `Ctrl-T` to [change strategy](#choosing-a-strategy). With [local usage history](#local-usage-history)
  enabled, `U` shows usage trends and estimates how many similar turns each plan has left.
  `caseback ask` and `a` use the same rules. `H` has a different provider
  review a session's work, read-only. `caseback ask --wait` lets a script, or another agent,
  use any provider as a sub-agent and get its reply
  ([route tasks across providers](#route-tasks-across-providers)).
- **Work in parallel.** `caseback ask --worktree` gives a task its own branch and checkout
  from the current commit. In the live view, press `Ctrl-G` in the `a` box.
- **[Coordinate a team](#coordinate-a-team-caseback-team).** Start with one Lead and
  let it bring in another provider to investigate, implement or review. Press `A` to
  inspect and approve a write request before a teammate starts. Press `B` to see
  the [project task board](#project-task-boards), including what can start next.
- **Let sessions talk.** `caseback send` types a message into a session that's already
  running, once it's free, and can wait for its reply. An agent can hand a fix to the
  session working on that pull request rather than ask you to pass it on. It's off until you
  turn it on ([message a running session](#message-a-running-session)).
- **[Check in from a browser or phone](#caseback-remote).** `caseback remote` serves a
  read-only dashboard on `127.0.0.1` for sessions, team boards and cached usage, with a
  terminal QR code for your own SSH local forward (`--phone`) or private Tailscale Serve
  HTTPS address (`--tailscale`). Add `--pair` to install it as a phone/browser app that
  stays signed in, and opt in to `--control` to read formatted replies, send messages,
  and approve or deny pending team delegations from paired devices.

> **Why "caseback"?** It's a watchmaking term. Most watches have a solid metal back, but
> some have an *exhibition caseback*: a glass window that lets you watch the movement work.
> caseback is that window for your agents.

It supports Claude Code, Codex CLI and Antigravity CLI out of the box. Each agent is read through its own
adapter, so others can be added without changing the rest of caseback
([supported agents](#supported-agents)).

![caseback in tmux with six sessions from Claude Code, Codex CLI and Antigravity CLI, and each one's usage limits; two need you, a Claude Code plan to approve and a Codex command to allow, the longest wait first. Enter opens the one with a plan to approve beside caseback, where the plan is approved and it gets back to work. Ctrl-\\ returns to caseback, with that session still selected. U shows example usage trends and estimated turns left. In the a prompt, Ctrl-G previews a new Git worktree for a separate task. Esc cancels the preview. n browses folders and previews Auto’s recommendation by role, plan and usage. Ctrl-T changes the strategy. Ctrl-E previews a Lead and eligible teammates. Esc returns to the manual provider, model and name pickers. m opens a message for the selected session and Esc cancels it. H on a finished Claude Code session asks another provider for a second opinion: caseback picks Codex CLI, which has more of its usage left than Antigravity CLI, starts it read-only beside caseback, and the reviewer's card says which session it's reviewing. The last two screens show a team working on a refund fix and its project board with completed, running, ready and blocked tasks.][demo]

<sub>The caseback pane is the real live view on `caseback --demo`'s made-up sessions; the
sessions beside it and the tmux window around it are mocked up for the recording. See
[Work from one screen](#work-from-one-screen-tmux).</sub>

## Why

If you run several agent sessions at once, you spend a lot of time cycling through
terminals to find the one waiting on a permission prompt, or the one that finished an hour
ago. caseback puts them side by side and sorts them so the sessions that need you come first,
and with tmux, `Enter` takes you straight to one.

If you pay for more than one agent, each plan runs out on its own schedule: one hits its
limit mid-week while another has room to spare, and each agent only ever checks its own
work. caseback reads every plan's usage, so it can share the work out: the next task goes
where there's room, and a second opinion comes from a different provider's models.

## What it shows

- **Who needs you, and since when.** Sessions waiting on you come first, the longest wait
  first, and say what they need: permission for a tool call, an answer to a question, or a
  plan to approve, with the plan's title. The header counts them and shows the longest wait.
- **What finished while you were away.** In the live view, a session that finishes its work
  is marked *done* until you look at it. Selecting it or opening it counts as looking, and
  `x` clears them all. A session you're in, or that's beside caseback, isn't marked: you saw
  it. caseback can't see you reading a session in some other terminal. The marks are kept
  when caseback restarts, for sessions still idle. `Tab` goes to the next session that
  needs you, waiting or done. When you come back to caseback, from a session or another
  window, it says in one line who finished or started waiting meanwhile.
- **Back after a restart.** If the machine restarted, or tmux did, since the live view last
  saw your sessions running, the footer says how many a restart ended, and `u` opens each
  one again in a tmux window of its own, in the same conversation. A session you closed
  yourself, with the machine and tmux carrying on, isn't offered. They are offered for
  three days. One that was read-only (Claude Code in plan mode, say) comes back read-only;
  one whose agent can't say how to reopen it that way isn't reopened, and stays offered.

For each session:

- **State.** Waiting on you, done, busy, watching, idle, or just started, and for how long;
  *other* (with caseback's reason) when it can't tell. A session
  whose sub-agents are still working in the background counts as busy, because the agent
  carries on by itself when they report back. One that has finished its turn but left a
  command running, such as a watch on CI, is *watching*: it wakes when the command reports.
- **Context.** How full the context window is, as a gauge, against the window's real size
  where caseback can find it: Codex CLI records it, and Claude Code reports it through
  caseback's [status line](#plan-usage-limits). Otherwise caseback guesses (1M for Gemini
  models or once a session is past 200k, else 200k). `--window` sets the size for every
  session instead. Claude Code compacts a conversation before its window is full (at 400k
  on a 1M model, unless you set it otherwise); once the status line has shown where, the
  gauge measures against that point, as Claude Code's own `/context` does. `⇣2` after
  it: the conversation has been compacted twice.
- **Prompt cache.** For Claude Code, with caseback's status line, a session that isn't
  working says how long its prompt cache stays warm (`cache warm 42m`): until then, its
  next prompt costs far less.
- **Activity.** Tool calls per minute over the last half hour, as a sparkline.
- **The thread.** The last prompt, what the agent is doing right now, and its recap when a
  session goes quiet (Claude Code writes one).
- **Quiet, or going round in circles.** A busy session that has written nothing for 5
  minutes, with no tool or sub-agent running, is marked *quiet*: it may be thinking hard,
  waiting out a rate limit, or stuck. One whose same call (the same command, say) has
  failed three times in ten minutes says so.
- **Sub-agents.** Claude Code, Codex CLI and Antigravity CLI show active sub-agents in the
  same rows (three at most, then how many more). Rows include the role, model, context,
  tool calls, elapsed time and task where available. Codex shows the task when the parent
  records the assignment with the child's ID. Antigravity uses the child's own prompt
  or conversation title. Missing details are omitted.
- **Work done.** Tool calls by type, files edited, turns, and tokens. Failed commands are in
  the details (`Space`).
- **Overlapping edits.** When two live sessions have both edited the same path in the
  last ten minutes, each card names the file and the other session. Press `Space` for
  the full list. Filtering keeps warnings about hidden sessions. This is a heads-up
  based on edits agents report. Shell commands can go unseen, and two paths through
  different symlinks can refer to the same file. Separate worktrees have distinct paths.
  In `--json`, `edit_overlaps` maps each shared absolute path to its session keys.
- **Where.** The folder, git branch, model and permission mode, and *read-only* if it was
  started in its agent's read-only mode, where it asks before changing anything.

Across all sessions, the header shows totals and, optionally,
[your plan's usage limits](#plan-usage-limits). When more than one agent is running, each
card says which agent it is.

## Supported agents

| Agent | Reads | Usage limits | Start and resume (`n`, `r`) |
| ----- | ----- | ------------ | --------------------------- |
| [Claude Code](https://code.claude.com) | `~/.claude` (or `$CLAUDE_CONFIG_DIR`) | 5-hour and weekly, [via the status line](#plan-usage-limits) | `claude`, `claude --resume` |
| [Codex CLI](https://learn.chatgpt.com/docs/codex/cli) (`codex`) | `~/.codex` (or `$CODEX_HOME`) | 5-hour and weekly, [from its own files](#plan-usage-limits) | `codex`, `codex resume` |
| [Antigravity CLI](https://antigravity.google) (`agy`) | `~/.gemini/antigravity-cli` | 5-hour and weekly, [via `agy usage`](#plan-usage-limits) | `agy`, `agy --conversation` |

With sessions from more than one agent on screen, each card names its agent on its top line,
in a colour of its own. `n` asks which agent to start once you've picked a folder.

The Codex CLI and Antigravity CLI adapters are new, built against Codex 0.175 and agy 1.5.27.
Both keep their state in undocumented formats, so a new release can break them: sessions
might then show as *new* or *busy* when they aren't. Please [report it][support] if they do.

Codex doesn't explicitly record an open approval prompt, so *needs permission* is
an estimate. caseback tracks each request to run outside the sandbox, including
requests through saved shell helpers it recognises. Other commands can finish
without clearing that request. A command you've approved can still look like
it's waiting until the command or its enclosing call returns. Approvals through
other tools, such as MCP, can still show as *busy*. A question Codex asks you in
its reply shows as *idle*, as it does for other agents.

Each running Codex conversation is held open (locked) either by the `codex` you run or by
Codex's background server (`codex app-server`). caseback is sure which conversation a
session is on when the session holds it, when the server is one the session started itself,
it holds just that conversation and no other session is relying on a server, or when the
session was started with
`codex resume <id>`. The server keeps running after the session that started it ends, and
later sessions share it: for those, caseback guesses from the folder when only one
conversation there could be the session's, and otherwise shows *other* (*conversation not
known yet*), as it does for a `codex fork` it can't place. `R` restarts a Codex session only
when caseback is sure: never on a guess. For one it guessed, close it with `X` and pick it up
with `r`, which resumes it by id, so caseback is sure from then on. "Resumed by id" comes
from the terminal's command line, so after `/new` in such a terminal, caseback still shows
the conversation it was started on.

Codex compresses a conversation it hasn't touched for a week. caseback can read those, for
`r`, when it runs on Python 3.14 or newer (`uv tool install --python 3.14 caseback`); on
older Pythons, `r` leaves them out. `codex resume` still finds them.

Other agents that keep their state on disk can be added with an adapter. See
[adding an agent].
An adapter can live in caseback or ship as its own package, and `caseback agents` lists
the ones installed. The adapter interface is new and may change before 1.0.

## Install

caseback needs Python 3.11 or newer on macOS or Linux. It has no dependencies. To jump into
sessions and start new ones, it also needs [tmux] (`brew install tmux` on macOS, or your
package manager on Linux); without it, caseback still shows everything.

```sh
uv tool install caseback     # or: pipx install caseback
```

To upgrade, run `uv tool upgrade caseback` (or `pipx upgrade caseback`), then `caseback`. If
an older caseback is running in tmux, it restarts as the new one, in the same place.

To try it without installing anything:

```sh
uvx caseback --demo
```

The demo shows made-up sessions, so it can't jump into them or start new ones.

## Use

```sh
caseback              # live view of every agent found, refreshed every 2 seconds
caseback --here       # stay in this terminal, even when tmux is running
caseback -a claude    # only Claude Code (repeat -a to pick several agents)
caseback doctor       # check configuration, optional tools and local session readers
caseback remote --demo  # try the read-only browser view with fictional data
caseback remote --phone # show a QR code for an existing SSH tunnel
caseback remote --tailscale https://mac.example.ts.net:8443 --pair    # pair & install as a phone app
caseback remote --tailscale https://mac.example.ts.net:8443 --control # interactive mode for paired devices
caseback agents       # which agents caseback can read, and which it found here
caseback --bell       # also ring the terminal bell when a session finishes, needs you, or an exhausted usage limit resets
caseback --all        # include sessions that have exited
caseback --once               # print one snapshot and exit
caseback --json               # print one snapshot as JSON, for scripts
caseback --watch              # the same, then a JSON line for each change
caseback wait                 # wait until a session needs you or finishes
caseback route --role review  # which provider and model would take a review right now
caseback ask "Add tests"      # start a session on the best provider, with this prompt
caseback ask --worktree "Add tests"  # give the task a new Git branch and checkout
caseback --compact            # start with compact 3-line cards
caseback --no-animation       # no spinners; redraw only for changes, keys, once a minute
caseback --no-usage-commands  # don't run agents' usage-limit commands
caseback --demo               # made-up multi-agent sessions, safe to screenshot
```

If a session looks wrong after an agent update, run `caseback doctor`. It checks the
configuration and reports session counts, unknown states and local usage data availability
without running usage commands. Configuration warnings and adapter errors give exit code 1.
Missing optional tools and an empty session list are informational. A successful check
can't detect every change to an agent's file format.

Run `caseback --help` for the rest. If tmux is running, plain `caseback` opens in a tmux
window of its own and takes your terminal there ([why](#work-from-one-screen-tmux)).

| Key             | Does                                                        |
| --------------- | ----------------------------------------------------------- |
| `↑` `↓` `j` `k` | Select a session (`←` `→` `h` `l` too)                      |
| `Enter`         | Jump into the session ([tmux](#work-from-one-screen-tmux)); otherwise show its details |
| `Ctrl-\`        | Come back to caseback; on caseback, widen the list or split it again |
| `Space`         | Show details: what's uncommitted, edited files, recent activity |
| `c`             | Toggle compact 3-line cards                                 |
| `Ctrl-L`        | Redraw the whole screen                                      |
| `/`             | Filter sessions by title, folder, branch, agent, model, status, or what it's doing |
| `Esc`           | Close details, filter or help; in `n` and `r`, go back a step or cancel; in `a` and `H`, cancel |
| `n`             | Start a new session with Auto or choose manually (tmux)      |
| `a`             | Ask with the best provider and model right now, routed by usage and role (tmux) |
| `U`             | [Usage history](#local-usage-history), estimated turns and Auto choices |
| `Ctrl-T`        | Cycle strategies in Auto, `a` or `H` |
| `Ctrl-E`        | Toggle Team mode in Auto or `a` (when `[teams] enabled = true`) |
| `Ctrl-Y`        | Try or undo a suggested provider and model for this launch |
| `Ctrl-G` in `a` | Toggle a new Git worktree for this task |
| `A`             | Review and approve or deny pending team delegations |
| `B`             | Show the selected team's [project task board](#project-task-boards) |
| `H`             | Second opinion / handoff on the selected session, routed to a different provider (tmux) |
| `m` / `M`       | Message the selected session / view local message history |
| `r`             | Pick up a past conversation (tmux)                          |
| `o`             | Open the session's folder                                   |
| `x`             | Clear every *done* mark                                     |
| `X`             | Close the session, after asking (`r` brings it back)        |
| `D`             | Close every idle session you've seen, after asking, saying the memory it frees |
| `R`             | Restart the session in the same conversation, after asking: picks up an update (tmux) |
| `g` `G`         | Go to the first or last session                             |
| `Tab`           | Go to the next session that needs you (waiting or done)     |
| `u`             | Reopen the sessions a restart ended, each in its own window (tmux) |
| `PgUp` `PgDn`   | Move a screen of sessions at a time                         |
| `?`             | Show all keyboard shortcuts                                 |
| `q`             | Quit                                                        |

In the `n` and `r` lists, type to narrow the list, use `↑` `↓` (or `Ctrl-N` `Ctrl-P`) to
choose, `Enter` to go on, `Backspace` to delete what you typed (`Ctrl-W` a word, `Ctrl-U`
all of it) and `Esc` to go back a step or cancel.

`n` opens on the folders inside the one caseback started in. `→` (or `Tab`) opens the
selected folder, `←` (or `Backspace`) goes up, and `Enter` picks the selected folder; `./`
is the folder you're in. Then `n` asks which agent (if you use more than one), which model,
and, for Claude Code, a name; `Enter` on the first choice keeps the agent's defaults. Typing narrows the folders shown, and a path such as
`~/Code/` jumps there. Folders you've used say when. `Ctrl-R` switches to just the folders
you've used recently, and back.

The live view shows status changes immediately. At the default refresh rate it
waits for the next poll to confirm a switch between *busy* and *waiting* before
moving the card.

Cards stay in place while you move between them. caseback re-sorts them 20 seconds after
your last key press, or when you come back from a session, so whoever needs you most is on
top again.

## Work from one screen (tmux)

With [tmux], caseback is where you work from: jump into a session, come back, and start
new ones. tmux keeps terminal sessions running in the background and can show several side
by side; caseback uses it to put a session next to the list.

**What you can jump to.** A session you can jump into runs in a tmux pane: any session you
start or pick up from caseback with `n` or `r`, and any you started yourself inside tmux.
A session running in a plain terminal tab says *not in tmux* on its card, and `Enter` shows
its details instead. caseback finds panes through the agent's process, so this works for any
agent whose adapter reports it.

**Getting there.** Start `caseback` while tmux is running and it opens in a tmux window of
its own, in the tmux session you used last, and takes your terminal there. You can leave
tmux at any time with `Ctrl-b d` (*detach*): everything keeps running, and `caseback` takes
you back. Quitting with `q` does the same: you're back in the terminal you started from, and
the sessions keep running in tmux. If caseback is already running in tmux, `caseback` goes back to it rather than
opening another. `--here` keeps caseback in the terminal you started it from.

**In and out.** Select a session and press `Enter`. Its pane moves onto the right half of
caseback's window, and you're in it. The next `Enter` swaps another session in, and the one
it replaces goes back to where the new one was. To come back, press `Ctrl-\` or click
caseback. Press `Ctrl-\` again to widen the list to the full window, and once more (or
`Enter`) to split it again. When you come back, the session you were in is still selected,
and the cards are sorted afresh, whoever needs you most on top (`g` goes there).

**New sessions.** `n` opens on the folders inside the one you started caseback in, and you
move around them as in a file manager (see the keys above); folders you've worked in say
when. `Ctrl-R` lists just the folders you've worked in, most recent first. Once you've
picked a folder, choose **Auto** or a specific agent.

**Auto** previews one provider and model, its plan if known, and the reason for the choice.
Leave the prompt blank for an interactive session or type the first task. `Tab` changes the
role, `Ctrl-T` changes the strategy, `↑` and `↓` pick another provider, and `Ctrl-G`
gives it a new Git worktree.
`Enter` starts the selected session. `Esc` goes back to manual selection. The
[router](#route-tasks-across-providers) uses the selected role, initially `default`.
It doesn't analyse the text of your prompt or start extra agents.

**Manual selection.** Pick an agent, then its default model, one it offers or any you type.
Claude Code sessions can also be given a name. `Enter` skips either question. `r` offers
your recent conversations by title, newest first, leaving out
any already running; for Claude Code it runs `claude --resume <id>` in the folder the
conversation began in. The session opens on caseback's right, and you're in it. If the agent
exits with an error or crashes, its pane stays open until you press `Enter`, so you can read
why.
Starting a session from outside tmux moves caseback into tmux first, starting tmux if it
isn't running. With no sessions running, caseback says how to start one.

**Updates.** An agent updates itself, but the sessions already running keep the old
version until they're restarted. A card marked `↑ 2.1.341` runs an older version than the
one now installed (`↑ update` for Antigravity CLI, which doesn't say which version a session
runs). Cards show it only for sessions caseback knows how to restart; `R` also needs the
session to be in tmux. `R`, then `y`, restarts it in its own pane: caseback closes it as `X` does, then picks
the same conversation up again (`claude --resume <id>`, `codex resume <id>`), so you keep its
history (one with no conversation yet just starts again). It does
the same for a session that's up to date, to pick up changed settings. caseback won't restart
a session while it's working or its sub-agents are. It says so if a session is waiting for
you, because whatever it asked is lost, and if it is *watching*: the command it left running
stops, and doesn't start again until you ask the session to. That way, a session that is
always watching something can still be restarted. Only the conversation comes back, in the permission mode it was in (for Claude
Code; except bypassing permissions, which you turn on again yourself) or on the model it was
on (for Codex), and read-only if it ran read-only (Codex's read-only sandbox, agy's plan
mode): other options it was started with aren't passed again. If the pane runs your own shell rather than the
session alone, caseback leaves it and opens the session in a new tmux window instead.

**Nothing is closed** unless you close it with `X` or `D`, or restart it with `R`, apart from
the session `caseback ask --wait` started, which it closes once it has its reply (not with
`--keep`). Sessions keep running when you leave
them, when caseback moves them
out of the way (each goes to a tmux window of its own, named after it), and when you quit
caseback (its window is then named after the session left in it).

**While you're away.** If caseback can't be seen, tmux's status line says when another
session needs you or finishes. A session that finishes while you're in it, or beside
caseback, isn't marked *done*: you saw it.

**With `--here`.** caseback stays in your terminal. `Enter` takes the terminal into tmux,
showing the session's pane zoomed to fill the window, and `Ctrl-\` (or `Ctrl-b d`) comes
back. A session you start opens in a tmux window of its own, the same way.

**About `Ctrl-\`.** Claude Code leaves this key alone. caseback binds it in tmux only while it
runs, only for the terminal you use caseback from, and never if you've bound it yourself; in
any other terminal the key does what it always did.

## Route tasks across providers

Auto, `a` and `caseback ask` use the same ranking. They consider the usage each
provider last reported, how fast it's going, your strategy and your preferences for
the project and role.
Reviews and exploration start read-only. You can ask a different provider for a
second opinion or let an agent hand off a task and wait for the answer. The choice follows rules you can read below, with no network
calls, API keys or model doing the choosing. Claude Code shares its usage only through its
status line, so [set that up](#plan-usage-limits) first, or caseback counts its usage as
unknown.

```sh
caseback route --role review                              # which would take it, and why
caseback ask --role code "Add pagination to the API"      # start it in a tmux window
caseback ask --role review --other-than claude --wait \
  --from claude:abc123 "Review the uncommitted diff"      # a sub-agent: wait for its reply
```

**In the live view (tmux).** `a` opens a box to type a prompt for the selected session's
folder (or the one caseback started in). `Tab` goes through the roles: `default`, `code`,
`review`, `explore`, `plan`, then any of your own; `review`, `explore` and `plan` start
read-only, and the box says so. Read-only is the agent's own mode for it: Claude Code's plan
mode, Codex's read-only sandbox, agy's plan mode. Each asks you before it changes anything
(to approve its plan, leave its sandbox or write a file) rather than being unable to, so
it's as safe as your answer. The box shows which provider would take it and the others
in order: `↑` `↓` (or `Ctrl-N` `Ctrl-P`) picks another. `Enter` starts it beside caseback,
and you're in it; `Esc` cancels. `Backspace`, `Ctrl-W` and `Ctrl-U` edit what you typed, and
a pasted line break becomes a space. `H` does the same for the selected session, on the
`review` role, with any provider but its own, and starts with a prompt that names the
session's uncommitted changes (if you've opened its details with `Space`) or its recap. The
new session's card says whose it is (`← review for …`), and the session it's for lists it.

**`caseback ask`** starts the session in a tmux window in the background (starting tmux if
it isn't running) and prints which pane; `Enter` on it in caseback jumps in. With `--wait`,
it acts as a sub-agent for a script or another agent: it waits until the session finishes its
turn, prints the session's last reply, and closes the session (its conversation stays
saved, for `r`; `--keep` leaves it open). If the session stops to ask you something, `ask`
says so on stderr and waits; jump in from caseback to answer. An agent's first session in a
folder may first ask whether to trust it, before caseback can see the session: `ask` says
so if one hasn't started on the prompt after 20 seconds. A turn that ends without a reply
(you declined what it asked, say) exits 1. One that stops to have its plan
approved counts as finished, and the plan is its reply. `--timeout` (default 1200 seconds)
gives up, leaving the session running. A prompt can be up to 120 KB (`-` reads it from
stdin); a larger one is refused, never cut short.

**Give a task its own Git worktree.** If other sessions are editing the same files,
use `--worktree` or press `Ctrl-G` in the `a` box before pressing Enter. The default
stays in the current folder. `H` always uses the original folder so the reviewer can
see its uncommitted changes.

```sh
caseback ask --worktree --dry-run "Add pagination"   # preview without creating anything
caseback ask --worktree --role code "Add pagination"
git worktree list                                  # find the checkout and its branch
```

Each launch creates a branch like `caseback/65e14c893a` in a sibling folder like
`../shop-caseback-65e14c893a`. It starts at the source checkout's current commit.
**Staged, unstaged and untracked files stay behind.** From a tracked subfolder such as
`shop/src`, the agent starts in the new checkout's `src`. You need a commit and permission
to create a sibling folder. If setup fails, caseback stops without starting the agent.
A worktree separates edits but shares Git history and refs. It doesn't restrict what an
agent can access.

The branch and checkout stay on disk after the session ends, even with `--wait`.
The creation notice goes to stderr so scripts can read the reply on stdout.
`--json` includes the launch directory in `cwd` and a `worktree` object with `path`,
`branch`, `commit` and `source`. A dry run previews a name without reserving it.
If launch fails after creation, check `git worktree list` for the retained checkout.

Review the agent's changes in that checkout with `git status` and `git diff`. Commit the
work you want to keep and merge the branch when ready. After closing the session, use
`git worktree remove <path>` from the original checkout to remove the clean worktree.
Git keeps the branch.

**Options**, for both `route` and `ask`: `--role`, `--cwd`, `-a` (use this agent only),
`--model` (and so its agent: `opus` is Claude Code's), `--other-than` (never this agent;
repeat it, or separate with commas), `--read-only` or `--no-read-only` (instead of what the
role says), and `--json`. `ask --dry-run` shows the pick and the command it would run, and
starts nothing. A role, agent or model caseback doesn't know is refused, rather than guessed
at.

**Exit codes.** 0 when it worked, 1 when no provider can take it (or no reply came),
2 for a request that can't be right, 124 when `--timeout` passes first, 130 when you
interrupt it. `route --json` and `ask --json` print the decision or the result, each with
its own `schema_version`.

### Choosing a strategy

Press `Ctrl-T` in Auto, `a` or `H` to preview the next strategy. For a single command,
try `caseback route --strategy reset` or `caseback ask --strategy economy "Check the tests"`.
The selected strategy also appears in `route --json`.

| Strategy | How Auto chooses |
| --- | --- |
| `balanced` (default) | Weighs remaining usage and your role preferences. Learned estimates can adjust the score by up to 10 points. |
| `quality` | Gives more weight to the first providers in your preferred order for that role. You decide what counts as quality. |
| `economy` | Removes the role bonus and favours remaining allowance. Estimates can adjust scores by up to 45 points once there are at least two providers eligible for a bonus and all of them have estimates. |
| `reset` | Favours usable allowance that resets within five hours. The closer the reset, the bigger the bonus. |

The extra bonuses require fresh usage below the high usage threshold and no forecast
of running out early. Every strategy respects exhausted limits and read-only requirements.

**How the pick is made.** Each provider that can take the task scores the room left in its
tightest usage window (100 minus the percentage used; 50 if its usage is unknown), plus 20
for the role's first choice, 14, 8 and 2 for the next. It loses 30 when that window is at or
above `high_usage_percent` (80), and 25 when, at its current pace, a limit would run out
before it resets. One whose limit has run out is skipped. Usage is as of the agent's last
report, made only while it runs. A reading over 15 minutes old shows its age (`as of 3h00m ago`).
Old readings contribute at most 25 points for remaining usage before role bonuses
and penalties. A reported 100% still blocks that provider until the window resets. Providers that can't take a prompt
or a read-only start, or aren't installed, are left out, and the reason says why. When an
idle session in the same folder still has a warm prompt cache, `route` mentions it, so you
can carry on there instead; it doesn't change the pick.

**Config** (optional). caseback reads `~/.config/caseback/config.toml` (or
`$XDG_CONFIG_HOME/caseback/config.toml`), and never writes it. The live view reads it when it
starts. Check `caseback doctor` for configuration errors. The live view, `route`,
`ask` and `usage` also report warnings.

```toml
[routing]
strategy = "balanced"
learn = false             # opt in to local usage history and suggestions
high_usage_percent = 80   # a window this full counts against its provider
show_warm_session = true  # mention a warm idle session in the same folder
default_order = ["claude", "codex", "antigravity"]   # for agents a role doesn't list

[providers.claude]       # also [providers.codex] or [providers.antigravity]
plan = "Team Premium"    # optional display label, including your seat type
model = "claude-opus-5-5"  # preferred model unless a role specifies one
effort = "high"          # optional, only for this model
capacity = 1.0           # your estimate, relative to other subscriptions

[roles.review]            # a built-in role, or one of your own (lowercase)
candidates = ["codex", { agent = "claude", model = "opus" }]
read_only = true
```

Set `model` to the model ID you prefer for that provider. It replaces the built-in
model choices. A model you specify for a role takes priority, and an explicit
`--model` takes priority over both. With no model specified or built in, the CLI
uses its own default.

Set `effort` to `low`, `medium` or `high` for a preferred model that supports it.
Auto, `a`, `H`, `route` and `ask` apply this only when they select that exact model.
If the model ID already includes the effort level, as with `gemini-4-neon-high`,
just set `model`. Manual launches and the provider's own settings are unchanged.

`capacity` is optional. If you find that one plan lets you do about twice as much
similar work, set its capacity to `2` and leave the others at `1`. This multiplies
the points for remaining usage, capped at 100. No boost applies to stale or
unknown usage, high usage, or a window predicted to run out before reset.
Values above 0 and up to 10 are accepted. Plan names alone never change the score.

A role's `candidates` are its order of preference, not a limit: other installed agents come
after them, in `default_order`. Giving a built-in role just `read_only` keeps its
candidates.

### Project preferences

Use a path in your personal config to limit which providers can start new sessions there.

```toml
[projects."~/Code/work"]
allow = ["claude", "codex"]
prefer = "claude"
strategy = "quality"
```

The closest matching folder supplies the whole rule, including in subfolders. Paths
resolve through symlinks. `allow` filters the manual `n` picker and routed launches,
including explicit `--agent` requests. An empty list blocks all new launches there.
A new task with `--worktree` uses the original folder's rule. `prefer` moves an
eligible provider to the front of the role order and can add 15 points. If
`allow` excludes the preferred provider, Caseback ignores `prefer` and warns you.
These preferences apply to new Caseback sessions. They don't control existing
conversations, resumes or commands run outside Caseback. Check `caseback doctor`
after editing your config, as unreadable files fall back to defaults.

### Local usage history

Set `learn = true` under `[routing]` and restart the dashboard. Press `U` to see
output tokens by day and week, active sessions by provider and model, observed
unused allowance just before resets and how often you took Auto's recommendation.
`Tab` switches between 7 and 30 days, `r` refreshes and `Esc` goes back.
Try `caseback --demo` for sample data, or `caseback usage --days 7` for your
own local totals without opening the dashboard.

- While the dashboard runs, Caseback compares fresh usage reports before and
  after an isolated turn. It skips overlapping work it can see on that provider,
  changed plans and windows that reset. Usage elsewhere on the same account
  can still affect the result. Activity while the dashboard is closed is missing.
- After at least three comparable observations with a measurable median change,
  Auto divides the remaining percentage by the median percentage per turn.
  It shows the smallest estimate among the windows it can measure, naming
  the window. Confidence is low until ten samples, then moderate. This is a
  rough estimate of similar turns, and a single task can take many turns.
  If the median is below 0.0001 percentage points, the report says the change
  is too small to estimate.
- Samples are grouped by provider, plan label, launch model, effort, role and
  window. Launches using the CLI default share a separate `default model`
  entry even when the CLI changes its default. Output totals still show the
  observed model. Sessions without a Caseback launch record use the observed model,
  default role and unknown effort. A model or effort change within the CLI
  may make the estimate less useful.
- If the same provider and model account for a majority of your explicit
  choices for a role in a checkout, with at least three picks, Auto can
  suggest them. Manual `n` choices count toward the default role. `Ctrl-Y`
  previews that pick for one launch, and pressing it again undoes it. Your
  configuration stays unchanged.

History is off by default. When enabled, Caseback stores counts, timestamps,
usage changes, provider and model IDs, roles and choices in a private local
database. It hashes project paths, session IDs and plan labels. It stores no
prompts or replies in usage history. Reads exclude entries older than 30 days.
Caseback removes expired entries on writes, at most once an hour.
Use `caseback usage --clear` to delete the records, including when
learning is off. Restart open dashboards to discard in-memory estimates.

## Message a running session

`caseback ask` starts a new session. `caseback send` reaches one that is already running and
already has the context, such as the session working on the pull request a fix belongs in.
An agent can run it from its own shell, so it doesn't have to hand you a message to paste
into the other session. It types the message into the session's tmux pane, as if you had
pasted it there. It is off until you turn it on:

```toml
[send]
enabled = true   # allow sending messages to idle tmux sessions
history = true   # optional local previews, off by default
```

```sh
caseback send --install-skill                            # optional, once per user
caseback send --history                                  # saved messages and observed replies
caseback send --list                                     # which sessions can take one now
caseback send invoices "Add the null check to your PR"   # words from its title or folder
caseback send claude:4f1c2b7e --wait "Is it merged?"     # its key; wait for its reply
caseback send --queue invoices - < note.md               # once it's free; text from stdin
```

**From the dashboard.** Restart caseback after editing the config. The footer shows
messaging availability for the selected session. Press `m` to see the recipient and
any reason delivery is blocked. Type your message, then press `Enter` to send or
`Esc` to cancel. The recipient stays fixed when cards move. Delivery checks run
again just before sending. Keep caseback open until you see confirmation.

**Local history.** Press `M` to read recent messages, `↑↓` to scroll, `r` to refresh
and `Esc` to close. With `history = true`, caseback keeps the last 50 entries.
Queued sends show sender, recipient, time and status. Only confirmed deliveries
include previews of the message and observed reply (up to 500 characters each).
History distinguishes queueing, delivery, waiting for a reply, completion, timeouts
and interruption. If a send was interrupted during delivery, check the recipient
before retrying. Dashboard sends watch for a reply for up to 20 minutes while
caseback stays open. CLI sends track replies only with `--wait`.
The private file `~/.cache/caseback/send/history.json` honours `$XDG_CACHE_HOME`.
Previews may contain sensitive information. Turning history off stops new records.
Delete that file to remove stored previews. `--dry-run` never adds an entry.

**Which session.** Every word you give has to be in the session's title, folder, branch,
agent or key (`agent:id`, or the start of one), case ignored. Its prompts and what it's
doing aren't searched, so the sending session's own conversation about the other one
doesn't match. Words that match more than one session are refused, with the matches listed.
A message never goes to the session `send` runs in. That session is found from caseback's
parent processes (an agent's shell tool runs it), or, for Codex, which runs commands from a
shared server, from the `CODEX_THREAD_ID` it gives each one. With no session found, the
message says it's from a terminal if `send` runs in one, or from an unknown sender.

**When it types.** Only into a session waiting for its next prompt (idle), never one that is
working, waiting on you, or yet to start a conversation (which may be asking whether to
trust its folder, or to update, where Enter would answer that). The session must run in a
tmux pane, as the program in the foreground of that pane's terminal, so a message can't
reach a shell or another program running there. caseback also holds off while the pane is
scrolled back, a key has been pressed in a terminal showing it in the last 5 seconds, or
the line the cursor is on holds anything left of the cursor besides an empty prompt's mark
(`❯`, `›` or `>`, as Claude Code, Codex and agy show): text typed there and not sent, or
another mode, such as Claude Code's `!` shell mode, where a message would run as a command.
A draft to the right of the cursor or on another line may go with the message. Clear
drafts before letting agents send to that pane. If the same conversation is open in
multiple processes, delivery is refused. `--queue` waits until it's free (`--timeout`, default 1200
seconds); without it, `send` says why it can't and exits 1. `--list` gives each session's
reason. Concurrent senders using the same cache take turns with a per-session lock
in `~/.cache/caseback/send/` (or under `$XDG_CACHE_HOME`). The lock file stays empty.
Use `--queue` to wait for the lock. `--dry-run` shows the target and the proposed message.

**What it types.** A line saying who it's from, then your message:

```
[caseback message 3f9a1c from Codex CLI session "Fix the login race" (codex:019a…) in ~/Code/web] Add the null check to your PR
```

It is pasted as one piece (bracketed paste, which Claude Code, Codex and agy all ask for),
with a space after it so the cursor isn't left on a word the agent would offer to complete
(Codex's `$skill`, Claude Code's `@file`), and then Enter is pressed. Control characters
are removed and tabs become spaces, so no part of it can act as a key. A message over
several lines starts below that line. An agent tmux says doesn't take a paste as one piece
is sent only single lines; tmux before 3.7 can't say, and then the agent's own request for
it decides, as it does for any paste. Claude Code shows a message
over several lines as pasted text. Before pressing Enter caseback checks the session is
still what runs in the pane; then it waits up to 20 seconds for the session's own files to
show the message's tag. If they don't, `send` says so and exits 1, without pressing Enter
again. The timeout covers queueing, delivery confirmation and waiting for a reply.
If it expires after Enter, check the session before retrying as the message may have arrived.

**`--wait`** tells the recipient to answer in its final response. Caseback prints that
answer for the caller. Sending a separate message back can leave both sessions waiting.
When Caseback can identify the senders and they share a cache, it rejects circular
waits before typing. Active sends use temporary empty lock files named with a random
message ID and hashes of the session keys. This works with history disabled too.

A plan awaiting approval counts as a reply. Claude Code may keep watching background
commands after answering. In that state, Caseback requires both a final answer and a
recorded turn end for the tagged prompt. It still only types into idle sessions.
If the session needs you, Caseback reports that on stderr. A replacement prompt or
process, or a session ending before verification, causes exit 1. Caseback leaves the
session open.

**Exit codes.** 0 once the session has taken the message (with `--wait`, once it has
replied); 1 when it can't be sent, or no reply came; 2 for a request that can't be right
(sending is off, the message is empty, or the words match more than one session); 124 when
`--timeout` passes first; 130 when you interrupt it. `--json` prints the result.

**Tell your agents.** Run `caseback send --install-skill` once to make messaging
discoverable in new sessions across your projects. It adds a small `caseback-send/SKILL.md`
under `~/.agents/skills/` for Codex and Antigravity, and under `~/.claude/skills/`
(or `$CLAUDE_CONFIG_DIR/skills/`) for Claude Code. Existing skills are never overwritten.
Installing the skill leaves messaging permissions unchanged. Remove those two files
to uninstall. Try asking “Ask the invoices session whether its change is ready and
report back.” If a sandbox blocks tmux, the agent may need permission to run
that specific Caseback command outside its sandbox.

**What to keep in mind.** With `send` on, one agent can prompt another, and the message
runs with the receiving session's permissions. Something that steers one session (a
prompt injection in a web page it read, say) could use that to reach the others. The first
line tells the receiving agent, and you, that the message isn't from you, but it can't stop
an agent from acting on it. Sessions outside tmux (the desktop app, an IDE, a terminal
without tmux) can't be reached. Text left unsent in a session's prompt box is only seen
on the line the cursor is on, and a message would be added to it, so caseback can't rule
that out. Senders sharing a cache use a per-session lock during delivery.

## Coordinate a team (`caseback team`)

Caseback Teams builds on routing and messaging with **Lead-coordinated delegation**: you
start one routed Lead session, and for non-trivial tasks the Lead decomposes independent
workstreams and delegates exploration, implementation, or independent review across
providers early while owning integration and verification. Caseback runs no planning model
of its own and leaves each provider's native subagents untouched.

Teams are off until you turn them on in `~/.config/caseback/config.toml`:

```toml
[teams]
enabled = true
max_agents = 4            # Lead + live teammates + reserved launches (2–16)
max_depth = 1             # hard limit: teammates cannot delegate further
cross_provider = true     # exclude the Lead's provider from delegation
approve_read_only = false # prompt in the dashboard before read-only teammates
approve_writes = true     # prompt in the dashboard before write-capable teammates
require_worktrees = true  # create a worktree for writes (requires a Git commit)
# worktree_root = "~/Code/.worktrees"  # optional base folder for team worktrees
```

**Start a Lead.** Press `Ctrl-E` in `n` → **Auto** or `a` to toggle Team mode for that launch.
Before you press Enter, Caseback previews the Lead, strategy, agent cap and eligible teammates
with remaining plan headroom. Only the Lead starts; its brief explains your local roles,
project rules and `caseback team` commands.

**Check the setup.** In the provider's shell, run `command -v caseback` and
`caseback team --help`. If the shell finds a different installation, use the full path
to the current executable. The Lead needs access to local process information and tmux
to verify its identity. Check the new pane for a folder trust prompt, including when a
teammate starts in a fresh worktree.

**Delegation, results and independent review.** From the verified Lead session:

```sh
caseback team install-skill                                    # optional, once per user
caseback team doctor                                           # check config, tmux, slots & sandbox
caseback team delegate --role explore "Investigate billing"    # read-only peer
caseback team delegate --role code --worktree "Add webhooks"   # write peer in a new worktree
caseback team status                                           # slots, roles, providers, needs & retirable
caseback team wait --any                                       # wait until any teammate finishes or needs input
caseback team result developer-1                               # state, diff summary & verified reply
caseback team result --wait --timeout 600 developer-1          # bounded wait (exits 124 on timeout)
caseback team review developer-1                               # independent read-only review
caseback team retire explorer-1                                # close finished pane & free slot (keeps reply/worktree)
caseback team note "Webhooks verify HMAC-SHA256 signatures"    # private shared note
```

The IDs in these examples assume the first developer is `developer-1`. Use the ID
returned by `delegate`. An idle teammate still counts towards the cap until it exits
or you run `caseback team retire MEMBER_ID` (which keeps its verified reply and
worktree). With the defaults, independent review needs a third eligible provider.

- **Dashboard grouping and approvals.** Teammates appear grouped under their Lead with role,
  provider, status, branch and aggregate output tokens, while keeping individual navigation,
  details (`Space`), messaging (`m`) and confirmation to close (`X`). When a delegation needs
  approval, the team header and footer notify you; press `A` to inspect the role, provider,
  permissions, checkout/worktree and full scrollable prompt, then press `y` or `n`. No
  worktree or pane is created before approval, and approvals fail immediately when no
  dashboard is attached.
- **Orphan indicators.** If the Lead finishes its turn or exits while teammates are still
  alive, the team header distinguishes an idle Lead from a missing one and leaves surviving
  teammates visible until you close them.
- **Worktree handback and accounting.** `review` runs read-only in the teammate's exact
  checkout, excluding the authoring provider (and the Lead's provider in cross-provider mode),
  with a diff summary relative to the base commit. Caseback never merges, commits or deletes
  worktrees automatically. Operational team state and notes stay private under
  `~/.cache/caseback/teams/<id>/`; when `[routing] learn = true` is enabled, `U` and
  `caseback usage` also show **Teams** delegation accounting by provider using only the opaque
  team ID.

### Project task boards

Use a board when work spans several sessions or one task needs another to finish.
From a verified Lead, save the tasks first. Each command returns an ID. This example
assumes an empty board.

```sh
caseback team task add --role explore "Find out why refunds can run twice"
caseback team task add --role explore "List missing refund test cases"
caseback team task add --after 1 --after 2 --worktree "Make refund retries safe"
caseback team task run 1
caseback team task run 2 --wait --retries 1
caseback team task list
caseback team task show 1
caseback team task run 3 --dry-run
caseback team task run 3 --wait
```

Tasks 1 and 2 can run in parallel. Task 3 stays blocked until both have verified
final replies. `done` means the teammate answered. Check its answer and changes
before starting dependent work. Caseback leaves that decision to the Lead. It
doesn't forward earlier replies or move changes between worktrees. Use
`caseback team review MEMBER_ID` for an independent review in the exact checkout.

**Resume a project.** Start a new Lead in the same project folder and run
`caseback team task list`. The board follows that folder across Leads. Each
worktree selected as a separate project has its own board. `show ID` gives the
full prompt and attempt history, plus the last attempt's verified reply and
worktree details when the original team cache still has them.
In the dashboard, select a team member and
press `B`, then `r` to refresh, ↑/↓ to scroll or Esc to return. With no Lead
running, `caseback team task list --folder .` and `show ID --folder .` read the
last saved state without querying tmux. All task commands support `--json`.

**Retry a failure.** Check the previous attempt and any changes it left behind.
Use `caseback team task retry ID --wait` for a new attempt. With `--wait`, you
can opt into up to three extra attempts using `--retries N`. Only a provider
error on the delegated turn triggers an automatic retry. Approval denials,
missing sessions and timeouts never trigger one. The default wait is 600 seconds
per attempt. `--timeout SECONDS` changes it. Exit 124 leaves the task running.

Every launch uses current routing, capacity, approval and worktree rules. A
task saved as read-only stays read-only. Earlier panes and worktrees remain
intact, so an idle teammate may still occupy a slot. Use `task cancel ID` for
unstarted or failed tasks, cancelling dependents first. This never stops a process.

**Storage.** Adding a task saves prompts, dependencies, permissions, attempt
IDs and failure reasons in a private SQLite file under
`${XDG_STATE_HOME:-~/.local/state}/caseback/boards/<folder-hash>/`. This is
separate from the team cache and usage history. Clearing usage leaves boards
intact. Keep task prompts free of secrets.

## Plan usage limits

Percentages show usage **consumed**. The header includes plan names when space permits.
caseback reads Codex's `plan_type` when present in the same local report as the limits.
For Claude Code it reads `subscriptionType` from `claude auth status --json`
when usage windows are available. A Team subscription may leave the seat type
unspecified. Set `plan = "Team Premium"` under `[providers.claude]` if that is your
seat. Antigravity's quota report doesn't identify the subscription, so you can
supply a label under `[providers.antigravity]`. A [configured label](#route-tasks-across-providers)
takes precedence and skips the separate plan lookup. The label is also available as `plan` in `--json` usage rows and
`route --json` choices. No account lookup is needed.

Claude Code shares your plan's 5-hour and weekly usage only with its
[status line](https://code.claude.com/docs/en/statusline) command. To show them
in caseback, make caseback that command. In `~/.claude/settings.json`:

```json
{
  "statusLine": { "type": "command", "command": "caseback claude statusline" }
}
```

Claude Code then shows a short status line (model, context used, and both limits), and
caseback saves the limits, and each session's context window size and where it compacts,
for the dashboard. This
replaces any status line you already have.

Codex CLI writes its limits into each conversation's file with every reply, so caseback
shows them as of Codex's latest reply, with nothing to set up.

Antigravity CLI keeps its limits on Google's servers, so caseback asks `agy usage --json` for
them, in the background, while an agy session is running, and at most once every 5 minutes.
It saves the answer in `~/.cache/caseback/antigravity/usage.json`. Each group of models has
its own allowances; groups you haven't used are left out, unless you haven't used any. `--no-usage-commands` turns this off.

When a limit is being used faster than its window goes by, so that at that pace it would
run out well before it resets, the header says when: `⚠ runs out ~Sun 18:48`. This comes
only from the agent's own percentage and how much of the window had gone when it reported
it, and says nothing until a tenth of the window has gone and half of it is used.

## JSON output

`caseback --json` prints every session, from every agent, with its state and activity, plus
usage limits and any agent that couldn't be read. The output has a
`schema_version`, which goes up when a field is removed or changes meaning. New fields can
appear at any time.

`caseback --watch` prints the same first, then one JSON line for each change, for as long
as it runs: a session `started` or `ended`, `needs-you`, is `done` (finished its work), or
changed `status` otherwise. Each says when, the session's state before, and the session as
`--json` has it.

`caseback send --list --json` reports `send_enabled` and each session's readiness.
`caseback send --history --json` reads the saved previews.
`caseback send --json` prints what it sent and any reply
([message a running session](#message-a-running-session)).

`caseback wait` blocks until a session needs you or finishes, prints that event as one
JSON line, and exits, so a script (or another agent) can wait on one:

```sh
caseback wait invoices --for done && say "invoices is done"
caseback wait --for needs-you --timeout 600   # exits 124 if nobody needs you in 10 minutes
```

Words narrow it to the sessions they match, as `/` does. `--for needs-you` and `--for idle`
are met by a session already so; `done` and `ended` only by a change after `wait` starts.
Both look every 2 seconds (`-i`), so a change that comes and goes in between isn't seen.

## Caseback Remote

Run `caseback remote --demo` to try the browser view without reading your agents.
For your own sessions, run `caseback remote`. Open the full link printed in the
terminal. Keep that link private. It grants read access until the command stops.
If you reload the page, reopen the original link. Press Ctrl-C in the terminal to stop.

The Python package includes the page, styles and JavaScript. The browser polls
every three seconds. Sessions shows waiting reasons, time in state and recent
tool activity. Teams shows pending delegation requests and saved task statuses
for teams visible in tmux. Use the original terminal to respond. Usage shows
the latest locally available reports without running provider usage commands.
Reports may be stale or missing.

Sessions from the same provider with the same project name get short labels.
These labels come from randomised IDs that change when Remote restarts.

### Open Remote on a phone

Caseback listens only on `127.0.0.1`. Choose an existing private connection
below. Both options use port 8765 on the computer unless you pass `--port`.
Add `--demo` to try either with fictional data first.

**SSH local forwarding**

1. Run `caseback remote --phone` on your computer.
2. In the phone's SSH client, connect to that computer. Forward
   `127.0.0.1:8765` on the phone to `127.0.0.1:8765` on the computer.
   If you chose another port, use it on both ends.
3. Keep the SSH connection open and scan the QR code. The phone's browser
   uses the local end of the tunnel. Without the tunnel the address points
   back to the phone itself. On iOS, switching to Safari often suspends SSH
   apps within seconds and drops the tunnel — keep the SSH client's
   background tunnel active or use Tailscale Serve instead.

**Tailscale Serve**

Connect both devices to your tailnet. Use a private [Tailscale Serve](https://tailscale.com/kb/1312/serve)
HTTPS address dedicated to Remote. Serve requires HTTPS enabled on the tailnet.
On macOS with the Tailscale app, the CLI lives at
`/Applications/Tailscale.app/Contents/MacOS/Tailscale` if `tailscale` is not on your `PATH`.

Run Serve in the foreground in a separate terminal — either on the default HTTPS port
(`tailscale serve 8765`) or, if port 443 is already in use or you want browser origin
isolation, on a dedicated HTTPS port such as `8443`:

```bash
tailscale serve --https=8443 8765
```

Check that Serve shows your own machine's HTTPS address and the target
`http://127.0.0.1:8765`. Keep it running. Avoid public Funnel links.

Use the exact URL printed by Serve in place of this example, then scan the QR code.

```bash
caseback remote --tailscale https://mac.example.ts.net:8443
```

Caseback accepts a machine's `.ts.net` address with an optional HTTPS port at
the root path. It can't verify the owner of the address or your forwarding setup.
Check the address before opening it. Caseback never configures SSH or Tailscale.
Stop the foreground Serve command separately with Ctrl-C when finished so it
doesn't forward to another program that later uses the port.

**Keep the QR code and link private.** Both contain the same temporary access
token. Anyone who can reach the dashboard and has the link can view it until
Remote stops. Browser history or sync may retain the link until Remote stops,
so open it in a private tab if you prefer. Scan again if you reload. The
terminal draws the QR locally in 45 columns and 23 rows; if your terminal's
line spacing prevents scanning, or colour is disabled, output is redirected or
the link exceeds 106 characters, open the printed link instead.

### Install Remote as a phone app (opt-in pairing)

If you want to install Caseback Remote to your phone's home screen and reopen it
whenever Tailscale and `caseback remote` are running (without re-scanning after
every restart or pull-to-refresh), start Remote once with `--pair`:

```bash
caseback remote --tailscale https://mac.example.ts.net:8443 --pair
```

Caseback prints a single-use 8-character pairing code (valid for 2 minutes,
locked after 5 wrong attempts) and a QR link:

- **Android Chrome:** scan the QR to pair immediately, then tap **Install app**
  (or Chrome's menu → **Install app**). The installed app shares Chrome's paired
  cookie and stays signed in across restarts.
- **iOS Safari:** open or scan the link (Safari leaves the code unconsumed so you
  don't burn it), tap Share → **Add to Home Screen**, open the installed
  **Caseback** icon, and enter the 8-character pairing code shown in your terminal.

Paired devices receive an `HttpOnly; SameSite=Strict` cookie (`__Host-caseback_remote`
with `Secure` over Tailscale Serve HTTPS; on loopback HTTP, cookies are shared across
ports on `127.0.0.1`). Only salted token hashes are stored locally under
`~/.local/state/caseback/remote-devices.json` (30-day fixed expiry, up to 32 devices).
The Service Worker caches only the static app shell so the installed app shows a clean
reconnect screen when Remote is stopped; `/api/snapshot` is never cached.

Manage paired devices anytime (revocation takes effect immediately on a running
server):

```bash
caseback remote devices
caseback remote revoke <device-id>
caseback remote revoke --all
```

### Interactive sessions (opt-in `--control`)

By default, `caseback remote` is strictly read-only and never exposes replies,
waiting questions or sending controls. To see what a session is asking, read its
latest reply, and send messages from a paired phone or browser, opt in explicitly
with `--control` (requires `[send] enabled = true` in `~/.config/caseback/config.toml`
and a paired device):

```bash
caseback remote --tailscale https://mac.example.ts.net:8443 --control
```

- Only **paired devices** get interactive session details (session title, model,
  git branch, context percentage, `waiting_on` prompt/question, last prompt,
  Markdown-formatted latest reply with one-tap copy, collapsible recent activity
  and edited files, and stuck-loop warnings), the message composer (`POST /api/send`),
  and pending Team delegation approve/deny review (`POST /api/approval`). Ephemeral
  `#token` links remain read-only even when `--control` is active.
- Messages go through Caseback's normal `caseback send` safety checks (tmux pane
  reachability, idle prompt check, copy-mode/typing guards, and session identity
  pinning). Your draft and session search/filter state stay intact across 3-second
  refreshes.

## How it works

Each agent has an adapter that reads the files the agent already keeps on disk and turns
them into one common shape. The dashboard only ever sees that shape. If an adapter fails,
for example after an agent changes its file format, the dashboard reports it and still shows
the other agents.

The Claude Code adapter reads the small file Claude Code keeps for each running session in
`~/.claude/sessions/` (whether a session is busy, idle, waiting or has a command running,
and why; in our checks it
matched what `claude agents --json` prints), and each conversation's transcript in
`~/.claude/projects/`, with its sub-agents' beside it. It reads
each transcript in full once, then reads only what has been added since, so it stays fast on
long sessions.

The Codex CLI and Antigravity CLI adapters find which sessions are running from the lock
file each running conversation holds open (for Codex, held by the session or by Codex's
background server), then read the conversation's own files: Codex's rollout files in
`~/.codex/sessions/`, and agy's transcripts and databases (from a private copy) in
`~/.gemini/antigravity-cli/`.

### What it touches

- **Connections.** Only `caseback remote` starts a local HTTP listener, on loopback.
  Caseback makes no outbound network requests. `agy usage` and `agy models`, which
  it runs for Antigravity CLI's limits and models (see below), ask Google's servers, as `agy`
  itself does.
- **Agents' files are read, never written.** caseback reads session files and transcripts;
  Codex's conversation names (`session_index.jsonl`) and model list (`models_cache.json`);
  the `package.json` beside an agent's installed program, for its version; and, for agents
  that don't record a session's git branch, the `.git/HEAD` file of its folder or the
  nearest folder above it.
  Opening a SQLite database writes beside it, even read-only, so caseback reads Antigravity
  CLI's databases from a copy in a private temporary folder, removed straight after.
  `caseback claude statusline` writes only in its own cache folder:
  `~/.cache/caseback/claude/limits.json`, and one file per session in `windows/` holding its
  context window size, and in `prompt-cache/` holding when its cache goes cold (each removed
  once it hasn't changed for a month). The live view keeps its
  *done* marks in `~/.cache/caseback/live/done.json`, and the sessions it saw running
  (agent, conversation id, folder, title and whether it was read-only, for `u`) in
  `running.json` beside it. A prompt for `a`, `H` or `caseback ask` too long to give tmux in
  one line is written to a file only you can read in `~/.cache/caseback/ask/`; the session's
  shell deletes it once read, and caseback deletes any left unread (tmux didn't start the
  session) once over an hour old, the next time it writes one. `caseback send` keeps empty
  per-session lock files in `~/.cache/caseback/send/` and, with history enabled,
  a private `history.json` and its lock there. Opt-in [usage history](#local-usage-history)
  uses `~/.cache/caseback/usage/history.sqlite3` and a random ID on each new
  tmux pane to associate it with the launch. Teams keeps separate state under
  `~/.cache/caseback/teams/<id>/`. This can include project and worktree paths, session
  identifiers, full approval prompts after a decision, notes, errors and collected replies.
  This cache is independent of learning and its 30-day retention period.
  `caseback usage --clear` leaves team state intact. All of these honour
  `$XDG_CACHE_HOME`. `config.toml` is read, never written.
- **No credentials.** Claude Code keeps credentials in `*.key` files next to the session
  files. caseback never opens them.
- **Checks plans and usage** unless you pass `--no-usage-commands`. The live view runs
  `claude auth status --json` in the background at most once every 15 minutes.
  One-off commands can wait up to three seconds. Only a recognised plan name is
  kept in memory. caseback never saves the status response or account identifiers.
  It runs `agy usage` only while Antigravity CLI is running, at most once every
  5 minutes, and saves the limits in `~/.cache/caseback/antigravity/usage.json`.
  When you pick Antigravity CLI in `n`, or give `route` or `ask` a `--model`, it runs
  `agy models` once (in the background, kept for 15 minutes) to list the models you can
  start on. Codex's list is read from its own
  `models_cache.json`.
- **Installs skills only on explicit request** with `caseback send --install-skill`
  or `caseback team install-skill`
  in the two personal skill folders [described above](#message-a-running-session).
- **Types into a session only for `caseback send` or `m`**, both off until `config.toml` has
  `[send] enabled = true`, and only into a session waiting for its next prompt, in a tmux
  pane where it is the foreground program, with no key pressed there in the last 5 seconds
  and only the prompt mark to the left of the cursor
  ([message a running session](#message-a-running-session)).
- **Creates a Git worktree only when you opt in.** `ask --worktree`, `Ctrl-G` in
  `a` and team launches requiring a worktree use `git rev-parse` and `git cat-file` to check the commit and folder. On launch,
  `git worktree add` creates a branch, a sibling folder and Git metadata. `git config`
  lists filters to disable before `git read-tree` populates the new checkout. Hooks,
  external filters and fetching are disabled during setup, so Git LFS files may be
  pointers and submodules are left uninitialized.
- **Starts sessions from the dashboard or CLI.** A Team Lead can launch teammates under
  your configured rules. The selected provider receives the task. You can also press `n`, `r`,
  `R`, `u`, `a` or `H`, or run `caseback ask`. Caseback runs the agent's own command (such as
  `claude --model=opus`, `claude --resume <id>` or `claude -- "<your prompt>"`) in a tmux
  pane. A prompt goes to the agent on its command line, so, like any program's arguments,
  other users of the machine can see it with `ps`. A model name read from an agent's files
  goes into that command only if it looks like one.
- **Ends a session only when you ask.** `X`, then `y`, asks the session's process to stop
  (SIGTERM, the polite way to ask a program to quit). First caseback checks the process is still that
  session's: the agent's own program, started when the session did. Claude Code sessions
  run by an app (the desktop app or an IDE) are left to that app. The conversation stays
  saved, so `r` picks it up again. If caseback opened the session's tmux pane, the pane
  closes too. `R`, then `y`, does the same and then runs the agent's resume command in that
  pane (keeping it open with tmux's `remain-on-exit` until then), or in a new tmux window if
  your own shell runs in the pane. `D`, then `y`, does the same for each idle session you've
  seen. `caseback ask --wait` ends the session it started the same way, once it has replied,
  after checking it is still the process in the pane it started (not with `--keep`, and not
  when it times out).
- **Checks which version is installed** by looking at the agent's program on your `PATH`
  (where `claude` or `codex` links to, or when `agy` last changed). It never runs it to ask.
- **Other programs it runs.** `ps`, to find which terminal each session runs in, which
  `agy` and `codex` processes (Codex's background server included) are running, that a
  process is still the session's before ending it, when a Claude Code session's process
  started (once a minute, so a session file left by a crash, whose process id another
  program now has, isn't taken for a running session), and, for `R` on a Claude Code
  session with no conversation yet, which permission mode it was started in; `lsof`, only
  while one of those runs and not on Linux (which has `/proc`), to find each one's folder and
  the conversations whose lock files it holds open (caseback never takes those locks itself); `open` (or `xdg-open`) when you press
  `o`; `ps` again when you press `D`, for the memory of the sessions it would close; `git` for worktrees as above, and when showing details or preparing a second opinion to read
  what its folder has changed and not committed (`git diff --numstat HEAD` and
  `git ls-files --others --exclude-standard`, told not to take git's optional locks or run
  anything git settings could add: external diff tools, text conversion, a file-system
  monitor, a pager, or a filter's clean command, such as Git LFS's; `git config` lists the
  filters to switch off); `ps` again while `caseback ask --wait` waits, to check the session
  it finds is the one it started; `ps` for `caseback send`, to find the session it runs in
  (its parent processes) and check a session is the foreground program in its terminal; and
  `tmux`. A session given a staged prompt has its shell
  read and delete the file (`cat`, `printf`, `rm`).
- **tmux, when you use it.** caseback asks tmux to move, zoom, swap and open panes; to start
  a server if none is running when you start a session; to attach your terminal and, with
  `--here` or when you quit, detach it again; to open a window for caseback itself; to name
  the windows it moves sessions into; and to restart a session in its own pane
  (`respawn-pane`, only once the session has ended there) or an older caseback as the new
  one. `caseback ask` starts its session in a background window (`new-window -d`, or a new
  detached tmux session if there's none). A session started with `a`, `H` or `caseback ask`
  is marked with its role (`@caseback-role`), and one started for another session with that
  session's key (`@caseback-parent`); only a valid role name or session key is ever set.
  Folders are passed so that tmux takes them as they are (a `#` in one is never a format).
  It marks its own pane (a `@caseback` pane option holding its version, and
  `@caseback-outside` when it brought your terminal into tmux) so it can find itself again, binds `Ctrl-\` while it runs inside tmux, and shows short
  messages on tmux's status line. Messages and window names are sent as plain text, so a
  session's title can't run tmux commands or restyle the status line. `caseback send` reads
  a pane's state, the line its cursor is on (`capture-pane`) and when a terminal showing it
  last had a key pressed (`list-clients`); then loads the message into a buffer of its own
  from stdin, never a command line (`load-buffer -`), pastes it and deletes the buffer
  (`paste-buffer -p -d`), and presses Enter (`send-keys`).
- **Safe display.** All text is stripped of control characters before it is drawn, so a
  tool's output can't send escape sequences to your terminal.

### Compatibility

The files caseback reads are internal to each agent and aren't documented. They can change
in any release, and caseback may then show less until it catches up. Adapters skip anything
they don't recognise rather than failing. The adapters are tested against Claude Code 2.1,
Codex CLI 0.175 and Antigravity CLI 1.5. If something looks wrong after an agent update, please
[open an issue](https://github.com/perpetual-software/caseback/issues).

Windows isn't supported yet.

caseback is an independent project. It is not made or endorsed by Anthropic or any other
agent vendor.

## Getting help

Questions, bugs and ideas all go in [GitHub issues](https://github.com/perpetual-software/caseback/issues).
See [SUPPORT.md][support] for what to include. Please report security issues privately, as
described in [SECURITY.md][security]. [ACCESSIBILITY.md][accessibility] covers screen
readers, colour and other ways of using caseback.

## Contributing

Bug reports and pull requests are welcome. See [CONTRIBUTING.md][contributing] for how to
set up, test and send a change. To add support for another agent, start with
[adding an agent] and open an issue so we can agree the approach.

## Licence

[MIT][licence] © Perpetual Software Ltd

---

Built and maintained by [Perpetual](https://perpetual.software). We build, ship and run
production software, with AI where it fits.

[licence]: https://github.com/perpetual-software/caseback/blob/main/LICENSE
[demo]: https://raw.githubusercontent.com/perpetual-software/caseback/main/docs/demo.gif
[adding an agent]: https://github.com/perpetual-software/caseback/blob/main/docs/adding-an-agent.md
[support]: https://github.com/perpetual-software/caseback/blob/main/SUPPORT.md
[security]: https://github.com/perpetual-software/caseback/blob/main/SECURITY.md
[accessibility]: https://github.com/perpetual-software/caseback/blob/main/ACCESSIBILITY.md
[contributing]: https://github.com/perpetual-software/caseback/blob/main/CONTRIBUTING.md
[tmux]: https://github.com/tmux/tmux/wiki
