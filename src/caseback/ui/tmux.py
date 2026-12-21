"""Everything caseback asks tmux to do.

Jumping from the live view into the tmux pane a session runs in, and back;
starting sessions in new panes; moving caseback itself into a tmux window of its
own; marking its pane (`@caseback`, its version) so it can find itself again;
naming the windows it moves sessions into; binding the back key; and short
messages on tmux's status line.

A session's pane is found by its terminal: the agent's process and the pane
share a tty, so this works for any agent, however the session was started.

caseback types into a pane only for `caseback send`, which is off until you turn it
on in config.toml, and only into a session waiting for its next prompt (see
`caseback.send`). Where it runs decides what Enter does:

- In a tmux pane of its own, the session's pane is moved next to caseback, on
  the right half of its window, and the next jump swaps another session in.
  caseback stays on screen; click it, or press Ctrl-\\, to come back.
- Outside tmux, the session's pane is zoomed to fill its window and your
  terminal attaches to tmux. Ctrl-\\ (or Ctrl-b d) detaches, back to caseback.

Ctrl-\\ is bound in tmux only while caseback runs, only acts in the terminal
you use caseback from, and is passed through untouched everywhere else.

Every call goes to the tmux server that `tmux` would pick on its own: the one
in `$TMUX`, else the default. Pane and session ids are only ever taken from
tmux's own listings and passed as separate arguments, never through a shell.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from caseback import __version__, learning
from caseback.agents.io import cache_path
from caseback.model import Session
from caseback.ui.text import char_width

Runner = Callable[[list[str]], "str | None"]
Feeder = Callable[[list[str], str], bool]  # a tmux command given text on its stdin
TtyReader = Callable[[list[int]], dict[int, str]]

PANE_ID = re.compile(r"%\d+")
TTY = re.compile(r"/dev/[\w/.-]+")
BACK_KEY = "C-\\"  # Ctrl-backslash: leaves common agent keys alone
BACK_KEY_NAME = "Ctrl-\\"
WINDOW_NAME = "caseback"
MARK = "@caseback"  # a pane option on the pane caseback runs in: its version
CAME_FROM_OUTSIDE = "@caseback-outside"  # set when caseback took your terminal into tmux
PARENT_OPTION = "@caseback-parent"  # set on a pane delegated by another session
LAUNCH_OPTION = "@caseback-launch"
ROLE_OPTION = "@caseback-role"  # set on a pane started for a routing role
TEAM_OPTION = "@caseback-team"  # opaque team id on Lead and teammate panes
SESSION_KEY = re.compile(r"^[a-z][a-z0-9-]{1,30}:[A-Za-z0-9._-]{1,128}$")
ROLE_TAG = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
TEAM_ID = re.compile(r"^[a-f0-9]{32}$")
INLINE_CMD_LIMIT = (
    4096  # stage larger args via private cache files to stay well below tmux ~16 KB IPC limit
)
LARGE_ARG_BYTES = 2048
STAGED_MAX_AGE = 3600.0  # seconds before an unread staged argument is swept
FAILED_TEXT = "caseback: that ended with an error. Press Enter to close."
FAILED = shlex.quote(FAILED_TEXT)
TEAM_ENV = ("XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME")
BASE_ENV = ("NO_COLOR", "FORCE_COLOR", "COLORTERM", *TEAM_ENV, "REDUCED_MOTION")
SESSION_ID = re.compile(r"\$\d+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# How long a message stays on tmux's status line. tmux doesn't draw that terminal's
# panes while one shows (typing clears it), so keep it short and rare.
MESSAGE_MS = 2000


def run_tmux(args: list[str]) -> str | None:
    """Run one tmux command; its output, or None if it failed or there is no server."""
    try:
        done = subprocess.run(
            ["tmux", *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def feed_tmux(args: list[str], text: str) -> bool:
    """Run one tmux command with `text` on its stdin (`load-buffer -`); whether it worked.
    Text given this way is never on a command line, where `ps` would show it."""
    try:
        done = subprocess.run(
            ["tmux", *args],
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def ttys_of(pids: list[int]) -> dict[int, str]:
    """Each process's terminal, named as tmux names it (`/dev/ttys003`, `/dev/pts/3`)."""
    if not pids:
        return {}
    try:
        out = subprocess.run(
            ["ps", "-o", "pid=", "-o", "tty=", "-p", ",".join(str(p) for p in pids)],
            capture_output=True, text=True, errors="replace", timeout=3, check=False,
        ).stdout  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return {}
    ttys: dict[int, str] = {}
    for line in out.splitlines():
        pid, _, tty = line.strip().partition(" ")
        tty = tty.strip()
        if pid.isdigit() and tty and tty not in ("?", "??", "-"):
            ttys[int(pid)] = tty if tty.startswith("/dev/") else f"/dev/{tty}"
    return ttys


def own_tty() -> str | None:
    try:
        return os.ttyname(sys.stdin.fileno())
    except (OSError, ValueError):
        return None


def clean(text: str, limit: int = 200) -> str:
    """Text safe to hand to tmux as a literal message.

    `display-message -l` stops formats such as `#(command)` being expanded, but
    tmux still applies `#[style]` when it draws the message; `##[` draws as `#[`.
    """
    return _CONTROL.sub("", text)[:limit].replace("#[", "##[")


@dataclass(frozen=True)
class Start:
    """A session to start in a new tmux pane."""

    line: str  # what the pane runs, with sh; see `shell_line`
    cwd: str
    env: tuple[str, ...] = ()  # names of variables to copy into it
    parent: str = ""  # validated parent session key, for @caseback-parent
    role: str = ""  # validated routing role, for @caseback-role
    team: str = ""  # validated opaque team id, for @caseback-team
    launch: learning.Launch | None = None
    on_pane: Callable[[str, Runner], None] | None = field(default=None, compare=False, repr=False)

    def record(self, run: Runner, pane: str) -> None:
        if self.launch and (key := self.launch.record()):
            run(["set-option", "-p", "-t", pane, LAUNCH_OPTION, key])


@dataclass(frozen=True)
class PaneTags:
    """Raw Caseback pane options, preserved so malformed tags are rejected, not ignored."""

    team: str = ""
    parent: str = ""
    role: str = ""
    launch: str = ""


@dataclass(frozen=True)
class Pane:
    id: str  # %3
    session: str  # $0, the tmux session the pane is in
    window: str  # @1
    tty: str
    pid: int = 0  # #{pane_pid} when requested


@dataclass(frozen=True)
class PaneState:
    """What decides whether text can be typed into a pane."""

    tty: str
    pid: int  # its root process
    dead: bool  # what ran in it has ended (kept open by remain-on-exit)
    in_mode: bool  # scrolled back (copy mode) or in another mode: keys go to tmux
    input_off: bool  # input to it is turned off
    # what runs in it takes a paste as one piece of text; None: tmux before 3.7 can't say
    bracketed_paste: bool | None


class Tmux:
    """What tmux knows about the sessions' terminals, refreshed with each snapshot."""

    def __init__(
        self,
        run: Runner = run_tmux,
        ttys: TtyReader = ttys_of,
        tty: str | None = None,
        feed: Feeder = feed_tmux,
    ) -> None:
        self.run = run
        self.feed = feed
        self.ttys = ttys
        self.tty = tty  # caseback's own terminal
        self.running = False  # a tmux server answered
        self.layout: dict[str, Pane] = {}  # every pane, by id
        self.zoomed: set[str] = set()  # windows showing one pane zoomed
        self.own_window: set[str] = set()  # windows named "caseback"
        self.panes: dict[str, Pane] = {}  # session key -> its pane
        self.launches: dict[str, str] = {}
        self.teams: dict[str, str] = {}  # session key -> validated opaque team id
        self.pane_tags: dict[str, PaneTags] = {}  # pane id -> raw Caseback options
        self.links: dict[str, tuple[str, str]] = {}  # child session key -> (parent key, role)
        self.viewed: set[str] = set()  # session keys on your screen in tmux
        self.own: Pane | None = None  # caseback's own pane, when it runs inside tmux
        self.clients: dict[str, str] = {}  # client tty -> the pane it is in
        self.home: str | None = None  # the client you use caseback from
        self.staged: str | None = None  # the pane caseback put beside itself
        self.bound = False  # the back key is bound, by us
        self.bound_for: str | None = None  # the client it takes back
        self.yours = False  # you bound the back key yourself, so caseback never does
        self.marked: str | None = None  # the pane marked as caseback's
        self.labels: dict[str, str] = {}  # pane id -> the name of the session in it
        self._prefix = ""

    @classmethod
    def find(cls) -> Tmux | None:
        """A Tmux, if tmux is installed and caseback has a terminal of its own."""
        tty = own_tty()
        if not shutil.which("tmux") or tty is None or not TTY.fullmatch(tty):
            return None
        return cls(tty=tty)

    @property
    def inside(self) -> bool:
        return self.own is not None

    def refresh(self, sessions: Iterable[Session]) -> None:
        fields = (
            "#{pane_id}\t#{session_id}\t#{window_id}\t#{pane_tty}\t#{window_zoomed_flag}"
            f"\t#{{window_name}}\t#{{{PARENT_OPTION}}}\t#{{{ROLE_OPTION}}}"
            f"\t#{{{LAUNCH_OPTION}}}\t#{{{TEAM_OPTION}}}"
        )
        listing = self.run(["list-panes", "-a", "-F", fields])
        self.running = listing is not None
        self.layout, self.zoomed, self.own_window = {}, set(), set()
        launches = {}
        teams = {}
        self.pane_tags = {}
        pane_links: dict[str, tuple[str, str]] = {}
        by_tty: dict[str, Pane] = {}
        for line in (listing or "").splitlines():
            parts = line.split("\t")
            if len(parts) < 6 or not PANE_ID.fullmatch(parts[0]):
                continue
            if not SESSION_ID.fullmatch(parts[1]):
                continue
            pane = Pane(parts[0], parts[1], parts[2], parts[3])
            self.layout[pane.id] = pane
            by_tty.setdefault(pane.tty, pane)
            if parts[4] == "1":
                self.zoomed.add(pane.window)
            if parts[5] == WINDOW_NAME:
                self.own_window.add(pane.window)
            raw_parent = parts[6] if len(parts) > 6 else ""
            raw_role = parts[7] if len(parts) > 7 else ""
            raw_launch = parts[8] if len(parts) > 8 else ""
            raw_team = parts[9] if len(parts) > 9 else ""
            if raw_parent or raw_role or raw_launch or raw_team:
                self.pane_tags[pane.id] = PaneTags(
                    team=raw_team, parent=raw_parent, role=raw_role, launch=raw_launch
                )
            parent = raw_parent if SESSION_KEY.fullmatch(raw_parent) else ""
            role = raw_role if ROLE_TAG.fullmatch(raw_role) else ""
            if TEAM_ID.fullmatch(raw_launch):
                launches[pane.id] = raw_launch
            if TEAM_ID.fullmatch(raw_team):
                teams[pane.id] = raw_team
            if parent or role:
                pane_links[pane.id] = (parent, role)
        self.own = by_tty.get(self.tty) if self.tty else None
        if self.own is not None and self.marked != self.own.id:
            self.run(["set-option", "-p", "-t", self.own.id, MARK, __version__])
            self.marked = self.own.id
        live = [s for s in sessions if s.alive and s.pid > 0]
        ttys = self.ttys([s.pid for s in live]) if by_tty else {}
        self.panes = {s.key: by_tty[t] for s in live if (t := ttys.get(s.pid, "")) in by_tty}
        self.launches = {
            key: launches[pane.id] for key, pane in self.panes.items() if pane.id in launches
        }
        self.teams = {key: teams[pane.id] for key, pane in self.panes.items() if pane.id in teams}
        self.links = {
            key: pane_links[pane.id] for key, pane in self.panes.items() if pane.id in pane_links
        }
        self.labels = {self.panes[s.key].id: s.label for s in live if s.key in self.panes}

        clients = self.run(["list-clients", "-F", "#{client_tty}\t#{pane_id}"]) if by_tty else None
        self.clients = {}
        for line in (clients or "").splitlines():
            client, _, pane_id = line.partition("\t")
            if TTY.fullmatch(client) and pane_id in self.layout:
                self.clients[client] = pane_id
        # Only your own client counts as looking, never another terminal attached to
        # the same server. Outside tmux, caseback's terminal is a client only while you
        # are in a session; inside, it is the client last seen showing caseback.
        own = self.own
        if own is None:
            self.home = self.tty
        else:
            showing = (c for c, p in self.clients.items() if self.layout[p].window == own.window)
            self.home = next(showing, self.home if self.home in self.clients else None)
        staged = self.layout.get(self.staged or "")
        if own is None or staged is None or staged.window != own.window:
            self.staged = None
        if own is not None and self.staged is None and own.window in self.own_window:
            # in caseback's own window, the one other pane is the one beside it
            others = [p.id for p in self.layout.values() if p.window == own.window and p != own]
            self.staged = others[0] if len(others) == 1 else None
        on_screen = self.on_screen(self.home)
        self.viewed = {key for key, pane in self.panes.items() if pane.id in on_screen}

    def on_screen(self, client: str | None) -> set[str]:
        """The panes a client is showing: its window's, or one if the window is zoomed."""
        current = self.clients.get(client or "")
        if current is None:
            return set()
        window = self.layout[current].window
        if window in self.zoomed:
            return {current}
        return {p for p, pane in self.layout.items() if pane.window == window}

    @property
    def caseback_on_screen(self) -> bool:
        return self.own is not None and self.own.id in self.on_screen(self.home)

    # ── moving between panes ────────────────────────────────────────────────
    def show(self, key: str) -> Pane | None:
        """Make the session's pane the one its window shows, filling the window."""
        pane = self.panes.get(key)
        if pane is None or self.run(["select-window", "-t", pane.id]) is None:
            return None
        self.run(["select-pane", "-Z", "-t", pane.id])  # -Z: stay zoomed if it was
        state = self.run(
            ["display-message", "-p", "-t", pane.id, "#{window_zoomed_flag} #{window_panes}"]
        )
        zoomed, _, count = (state or "").strip().partition(" ")
        if zoomed == "0" and count.isdigit() and int(count) > 1:
            self.run(["resize-pane", "-Z", "-t", pane.id])
        return pane

    def attach(self, pane: Pane) -> list[str]:
        """The command that puts this terminal into tmux, showing `pane`."""
        return ["tmux", "attach-session", "-t", pane.session]

    def beside(self, key: str) -> str | None:
        """From inside tmux, put the session's pane on caseback's right and go to it.

        The first jump moves the pane into caseback's window; later jumps swap the
        new pane with the one already there, so nothing is closed or lost. Returns
        the client you use caseback from, or None if it couldn't.
        """
        own, target, client = self.own, self.panes.get(key), self.home
        if own is None or target is None or client is None or client not in self.clients:
            return None
        if own.window in self.zoomed:
            self.run(["resize-pane", "-Z", "-t", own.id])  # unzoom, to make room
        if target.window != own.window:
            if self.staged and self.staged != target.id:
                alone = [p for p in self.layout.values() if p.window == target.window] == [target]
                moved = self.run(["swap-pane", "-s", target.id, "-t", self.staged])
                if moved is not None and alone:
                    self.name_window(target.window, self.staged)  # it now holds that session
            else:
                moved = self.run(["join-pane", "-h", "-l", "50%", "-s", target.id, "-t", own.id])
            if moved is None:
                return None
            self.staged = target.id
        self.run(["select-pane", "-t", target.id])
        return client

    def tag_pane(self, pane: str, *, parent: str = "", role: str = "", team: str = "") -> None:
        """Mark `pane` with validated parent session key, routing role and/or team id."""
        if not PANE_ID.fullmatch(pane):
            return
        if parent and SESSION_KEY.fullmatch(parent):
            self.run(["set-option", "-p", "-t", pane, PARENT_OPTION, parent])
        if role and ROLE_TAG.fullmatch(role):
            self.run(["set-option", "-p", "-t", pane, ROLE_OPTION, role])
        if team and TEAM_ID.fullmatch(team):
            self.run(["set-option", "-p", "-t", pane, TEAM_OPTION, team])

    def server_id(self) -> str:
        """Identity of this tmux server (socket path and server pid), or '' if unreachable."""
        out = self.run(["display-message", "-p", "#{socket_path}\t#{pid}"])
        if not out:
            return ""
        socket_path, _, pid = out.strip().partition("\t")
        return f"{socket_path}:{pid}" if socket_path and pid.isdigit() else ""

    def has_attached_dashboard(self) -> bool:
        """True only when a live caseback dashboard pane is in a session with an attached client."""
        panes = self.run(
            [
                "list-panes",
                "-a",
                "-F",
                f"#{{pane_id}}\t#{{session_id}}\t#{{pane_dead}}\t#{{{MARK}}}",
            ]
        )
        if not panes:
            return False
        dashboard_sessions: set[str] = set()
        for line in panes.splitlines():
            parts = line.split("\t")
            if (
                len(parts) >= 4
                and PANE_ID.fullmatch(parts[0])
                and SESSION_ID.fullmatch(parts[1])
                and parts[2] != "1"
                and parts[3]
            ):
                dashboard_sessions.add(parts[1])
        if not dashboard_sessions:
            return False
        clients = self.run(["list-clients", "-F", "#{client_tty}\t#{session_id}"])
        for line in (clients or "").splitlines():
            client, _, session_id = line.partition("\t")
            if TTY.fullmatch(client) and session_id in dashboard_sessions:
                return True
        return False

    def pane_pid(self, pane: str) -> int:
        """`pane`'s root process id if it exists and is not dead; else 0."""
        if not PANE_ID.fullmatch(pane):
            return 0
        state = self.run(["display-message", "-p", "-t", pane, "#{pane_dead}\t#{pane_pid}"])
        if state is None:
            return 0
        dead, _, pid = state.strip().partition("\t")
        if dead == "1" or not pid.isdigit():
            return 0
        return int(pid)

    def pane_state(self, pane: str) -> PaneState | None:
        """`pane`'s state, or None if there is no such pane."""
        if not PANE_ID.fullmatch(pane):
            return None
        fields = (
            "#{pane_tty}\t#{pane_pid}\t#{pane_dead}\t#{pane_in_mode}\t#{pane_input_off}"
            "\t#{bracket_paste_flag}"
        )
        state = self.run(["display-message", "-p", "-t", pane, fields])
        parts = (state or "").rstrip("\n").split("\t")
        if len(parts) != 6 or not TTY.fullmatch(parts[0]):
            return None
        tty, pid, dead, mode, off, paste = parts
        return PaneState(
            tty=tty,
            pid=int(pid) if pid.isdigit() else 0,
            dead=dead == "1",
            in_mode=mode not in ("", "0"),
            input_off=off == "1",
            bracketed_paste=None if paste == "" else paste == "1",
        )

    def typed_in_since(self, pane: str, since: float) -> bool:
        """Whether a terminal showing `pane` has had a key pressed since `since` (epoch
        seconds): someone may be typing there."""
        if not PANE_ID.fullmatch(pane):
            return False
        listing = self.run(["list-clients", "-F", "#{pane_id}\t#{client_activity}"])
        for line in (listing or "").splitlines():
            shown, _, active = line.partition("\t")
            if shown == pane and active.isdigit() and int(active) >= since:
                return True
        return False

    def before_cursor(self, pane: str) -> str | None:
        """What `pane` shows on the cursor's line, left of the cursor: at an agent's prompt,
        its prompt mark and anything typed there and not sent. None if the cursor is hidden
        or tmux can't say."""
        if not PANE_ID.fullmatch(pane):
            return None
        state = self.run(
            ["display-message", "-p", "-t", pane, "#{cursor_flag}\t#{cursor_x}\t#{cursor_y}"]
        )
        shown, _, rest = (state or "").strip().partition("\t")
        x, _, y = rest.partition("\t")
        if shown != "1" or not x.isdigit() or not y.isdigit():
            return None
        line = self.run(["capture-pane", "-p", "-t", pane, "-S", y, "-E", y])
        if line is None:
            return None
        cells, left = 0, []
        for ch in line.rstrip("\n"):
            if cells >= int(x):
                break
            left.append(ch)
            cells += char_width(ch)
        return "".join(left)

    def paste(self, pane: str, text: str) -> bool:
        """Paste `text` into `pane` as one piece: bracketed, if what runs there asked for
        that, so its line breaks don't send it. Through a buffer of its own, deleted once
        pasted, and loaded from stdin, never a command line."""
        if not PANE_ID.fullmatch(pane):
            return False
        buffer = f"caseback-send-{secrets.token_hex(6)}"
        if not self.feed(["load-buffer", "-b", buffer, "-"], text):
            return False
        if self.run(["paste-buffer", "-p", "-d", "-b", buffer, "-t", pane]) is None:
            self.run(["delete-buffer", "-b", buffer])
            return False
        return True

    def press_enter(self, pane: str) -> bool:
        """Press Enter in `pane`."""
        if not PANE_ID.fullmatch(pane):
            return False
        return self.run(["send-keys", "-t", pane, "Enter"]) is not None

    def pane_alive(self, pane: str) -> bool:
        """True if `pane` still exists and has not exited (`pane_dead == 0`)."""
        if not PANE_ID.fullmatch(pane):
            return False
        state = self.run(["display-message", "-p", "-t", pane, "#{pane_dead}"])
        return state is not None and state.strip() == "0"

    def kill_pane(self, pane: str) -> bool:
        """Close `pane` in tmux without touching other panes or worktrees."""
        if not PANE_ID.fullmatch(pane):
            return False
        return self.run(["kill-pane", "-t", pane]) is not None

    def start_beside(
        self, start: Start, *, parent: str = "", role: str = "", team: str = ""
    ) -> str | None:
        """From inside tmux, start a session in a new pane on caseback's right.

        The session already there moves to a window of its own, so nothing is
        closed. Returns the client you use caseback from, or None if it couldn't.
        """
        own, client = self.own, self.home
        if own is None or client is None or client not in self.clients:
            return None
        if own.window in self.zoomed:
            self.run(["resize-pane", "-Z", "-t", own.id])
        if self.staged in self.layout and self.layout[self.staged].window == own.window:
            # to a window of its own, named after its session
            self.run(["break-pane", "-d", "-s", self.staged, *self.name_option(self.staged)])
        made = self.run(
            ["split-window", "-h", "-l", "50%", "-t", own.id, "-c", start_dir(start.cwd),
             "-P", "-F", "#{pane_id}", *start_env(start), "sh", "-c", start.line]
        )  # fmt: skip
        pane = (made or "").strip()
        if not PANE_ID.fullmatch(pane):
            return None
        start.record(self.run, pane)
        self.tag_pane(
            pane,
            parent=parent or start.parent,
            role=role or start.role,
            team=team or start.team,
        )
        self.staged = pane
        return client

    def start_window(
        self, start: Start, *, parent: str = "", role: str = "", team: str = ""
    ) -> Pane | None:
        """From outside tmux, start a session in a new tmux window, ready to attach to.

        It goes in the tmux session you used last, or a new one if none is running.
        """
        session = latest_session(self.run)
        where = ["new-window", "-t", f"{session}:"] if session else ["new-session", "-d"]
        made = self.run(
            [*where, "-c", start_dir(start.cwd),
             "-P", "-F", "#{pane_id}\t#{session_id}\t#{window_id}",
             *start_env(start), "sh", "-c", start.line]
        )  # fmt: skip
        parts = (made or "").strip().split("\t")
        if len(parts) != 3 or not PANE_ID.fullmatch(parts[0]) or not SESSION_ID.fullmatch(parts[1]):
            return None
        start.record(self.run, parts[0])
        self.tag_pane(
            parts[0],
            parent=parent or start.parent,
            role=role or start.role,
            team=team or start.team,
        )
        return Pane(parts[0], parts[1], parts[2], "")

    def server_started(self) -> float | None:
        """When the tmux server started; None if none is running."""
        out = self.run(["display-message", "-p", "#{start_time}"])
        try:
            return float((out or "").strip())
        except ValueError:
            return None

    def keep_open(self, pane: str, keep: bool) -> bool:
        """Keep `pane` open when what runs in it ends (for a restart), or stop keeping it."""
        if not PANE_ID.fullmatch(pane):
            return False
        flag = ["remain-on-exit", "on"] if keep else ["-u", "remain-on-exit"]
        return self.run(["set-option", "-p", "-t", pane, *flag]) is not None

    def restart_in(self, pane: str, start: Start) -> bool:
        """Run `start` in `pane`, whose session has ended, in its place.

        Only if nothing else runs there: the pane is dead (kept open by
        `keep_open`), or it is caseback's own wrapper waiting for Enter after the
        session ended (caseback before 0.5 waited like that after a SIGTERM too).
        A pane where your own shell runs is left alone: False.
        """
        if not PANE_ID.fullmatch(pane):
            return False
        state = self.run(
            ["display-message", "-p", "-t", pane, "#{pane_dead}\t#{pane_start_command}"]
        )
        if state is None:
            return False
        dead, _, started = state.rstrip("\n").partition("\t")
        if dead == "1":
            kill: list[str] = []
        elif started.startswith("sh -c ") and FAILED_TEXT in started:
            kill = ["-k"]  # only its wrapper's `read` is left to end
        else:
            return False
        made = self.run(
            ["respawn-pane", *kill, "-t", pane, "-c", start_dir(start.cwd),
             *start_env(start), "sh", "-c", start.line]
        )  # fmt: skip
        return made is not None

    def start_hidden_pane(
        self, start: Start, near: str = "", *, parent: str = "", role: str = "", team: str = ""
    ) -> Pane | None:
        """Start a session in a hidden tmux window and return its `Pane` (with tty & pid)."""
        session = self.layout[near].session if near in self.layout else latest_session(self.run)
        where = ["new-window", "-d", "-t", f"{session}:"] if session else ["new-session", "-d"]
        fmt = "#{pane_id}\t#{session_id}\t#{window_id}\t#{pane_tty}\t#{pane_pid}"
        made = self.run(
            [*where, "-c", start_dir(start.cwd), "-P", "-F", fmt, *start_env(start),
             "sh", "-c", start.line]
        )  # fmt: skip
        parts = (made or "").strip().split("\t")
        if (
            len(parts) < 4
            or not PANE_ID.fullmatch(parts[0])
            or not SESSION_ID.fullmatch(parts[1])
            or not TTY.fullmatch(parts[3])
        ):
            return None
        pid = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        start.record(self.run, parts[0])
        self.tag_pane(
            parts[0],
            parent=parent or start.parent,
            role=role or start.role,
            team=team or start.team,
        )
        return Pane(parts[0], parts[1], parts[2], parts[3], pid)

    def start_hidden(self, start: Start, near: str) -> bool:
        """Start a session in a new window of the tmux session pane `near` was in,
        without switching anyone to it."""
        session = self.layout[near].session if near in self.layout else latest_session(self.run)
        where = ["new-window", "-d", "-t", f"{session}:"] if session else ["new-session", "-d"]
        made = self.run(
            [*where, "-c", start_dir(start.cwd), *start_env(start), "sh", "-c", start.line]
        )  # fmt: skip
        return made is not None

    def bind_back(self, client: str) -> bool:
        """Make Ctrl-\\ take `client` back to caseback, unless the key is already yours.

        Pressed on caseback itself, it widens the list to the full window, or splits it
        again.

        Every other client gets the key passed through, exactly as if unbound.
        """
        if not TTY.fullmatch(client):
            return False
        if self.yours:
            return False
        if not self.bound and self.run(["list-keys", "-T", "root", BACK_KEY]) is not None:
            self.yours = True  # you (or another caseback) bound it: leave it alone
            return False
        own = self.own
        back = "detach-client"
        if own is not None:
            # from a session, back to caseback; on caseback, the list full width or split again
            on_caseback = f"#{{==:#{{pane_id}},{own.id}}}"
            go_back = f"switch-client -t {own.id} ; select-pane -t {own.id}"
            back = f'if-shell -F "{on_caseback}" "resize-pane -Z -t {own.id}" "{go_back}"'
        is_you = f"#{{==:#{{client_tty}},{client}}}"
        bound = self.run(
            ["bind-key", "-T", "root", BACK_KEY, "if-shell", "-F", is_you, back, "send-keys -H 1c"]
        )
        self.bound = self.bound or bound is not None
        if bound is not None:
            self.bound_for = client
        return bound is not None

    def leave(self) -> None:
        """caseback is quitting: tidy up what it changed in tmux.

        If caseback brought your terminal into tmux, it takes it back out (detaches),
        so quitting leaves you where you started; the sessions keep running in tmux.
        """
        self.unbind_back()
        own = self.own
        if own is None:
            return
        outside = self.run(["show-options", "-p", "-q", "-v", "-t", own.id, CAME_FROM_OUTSIDE])
        if (outside or "").strip():
            self.run(["set-option", "-p", "-u", "-t", own.id, CAME_FROM_OUTSIDE])
            if self.home and self.caseback_on_screen:
                self.run(["detach-client", "-t", self.home])
        if own.window not in self.own_window:
            return
        # the window is the session's now: name it after the session left in it
        if not (self.staged and self.name_window(own.window, self.staged)):
            self.run(["set-option", "-w", "-t", own.window, "automatic-rename", "on"])

    def window_name(self, pane: str) -> str | None:
        """A tmux window name for the session in `pane`, if it is one."""
        label = clean(self.labels.get(pane, ""), 30).replace("#", "").strip()
        return label or None

    def name_option(self, pane: str) -> list[str]:
        name = self.window_name(pane)
        return ["-n", name] if name else []

    def name_window(self, window: str, pane: str) -> bool:
        name = self.window_name(pane)
        return name is not None and self.run(["rename-window", "-t", window, name]) is not None

    def unbind_back(self) -> None:
        if self.bound:
            self.run(["unbind-key", "-T", "root", BACK_KEY])
            self.bound, self.bound_for = False, None

    def tell(self, client: str, message: str) -> bool:
        """A short message on one client's status line. `-l`: never expanded as a format."""
        args = ["display-message", "-l", "-c", client, "-d", str(MESSAGE_MS), clean(message)]
        return self.run(args) is not None

    def prefix(self) -> str:
        """tmux's prefix key, as people write it: "Ctrl-b"."""
        if not self._prefix:
            raw = clean((self.run(["show-options", "-gv", "prefix"]) or "").strip(), 20)
            self._prefix = f"Ctrl-{raw[2:]}" if raw.startswith("C-") else raw or "Ctrl-b"
        return self._prefix


def latest_session(run: Runner) -> str | None:
    """The tmux session you used last, if a server is running."""
    listing = run(["list-sessions", "-F", "#{session_last_attached}\t#{session_id}"])
    recent = []
    for line in (listing or "").splitlines():
        last, _, session = line.partition("\t")
        if SESSION_ID.fullmatch(session):
            recent.append((int(last) if last.isdigit() else 0, session))
    return max(recent)[1] if recent else None


def start_dir(folder: str) -> str:
    """`folder` for tmux's `-c`, which it expands as a format: `#` doubled, so a folder
    named `notes#Work` (or `#(…)`) is that folder, never a format or a command."""
    return folder.replace("#", "##")


def start_env(start: Start) -> list[str]:
    """`-e` options for a session's pane: its agent's variables, and your PATH.

    A tmux server started elsewhere has its own PATH, where an agent installed with a
    version manager (nvm, say) may not find the `node` its script starts with.
    """
    # A pre-existing server may have different locations for boards, team records and policy.
    team_env = TEAM_ENV if start.team else ()
    return passed_env(("PATH", *start.env, *team_env))


def passed_env(names: Iterable[str] = BASE_ENV) -> list[str]:
    """`-e NAME=value` for settings a new tmux pane wouldn't otherwise have."""
    seen: set[str] = set()
    args: list[str] = []
    for name in names:
        if not name or name in seen:
            continue
        seen.add(name)
        value = os.environ.get(name)
        if value:
            args += ("-e", f"{name}={value}")
    return args


def _sweep_staged(folder: Path, now: float) -> None:
    """Remove staged arguments no pane ever read (tmux failed to start it, say)."""
    for p in folder.glob("arg-*"):
        try:
            if now - p.stat().st_mtime > STAGED_MAX_AGE:
                p.unlink(missing_ok=True)
        except OSError:
            continue  # read and removed by its pane meanwhile, or not ours to remove


def _stage_arg(value: str) -> Path:
    """Write a large argument to a private 0600 file under `~/.cache/caseback/ask/`.

    The pane's shell deletes it once read; any left over from a pane that never
    started are swept here after `STAGED_MAX_AGE`.
    """
    path = cache_path("ask", f"arg-{os.getpid()}-{secrets.token_hex(6)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        path.parent.chmod(0o700)  # its file names are no one else's business either
    _sweep_staged(path.parent, time.time())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, value.encode("utf-8"))
    finally:
        os.close(fd)
    return path


def _command_line(path: str, args: Sequence[str], *, exec_cmd: bool = False) -> str:
    """Shell-quoted invocation, staging oversized arguments via private cache files so
    large prompts never hit tmux's ~16 KB IPC command-length limit."""
    direct = shlex.join([path, *args])
    if len(direct.encode("utf-8")) <= INLINE_CMD_LIMIT:
        return f"exec {direct}" if exec_cmd else direct
    setup: list[str] = []
    parts = ["exec", shlex.quote(path)] if exec_cmd else [shlex.quote(path)]
    for i, arg in enumerate(args):
        if len(arg.encode("utf-8")) > LARGE_ARG_BYTES:
            staged = _stage_arg(arg)
            qpath = shlex.quote(str(staged))
            var = f"_cb_a{i}"
            # trailing x preserves newlines that POSIX $(...) would otherwise strip
            setup.append(f"{var}=$(cat {qpath} && printf x); rm -f {qpath}; {var}=${{{var}%x}}")
            parts.append(f'"${var}"')
        else:
            parts.append(shlex.quote(arg))
    prefix = "; ".join(setup) + "; " if setup else ""
    return prefix + " ".join(parts)


def shell_line(
    command: Sequence[str],
    *,
    pause_on_fail: bool = True,
    which: Callable[[str], str | None] | None = None,
) -> str | None:
    """One line for tmux to run in a new pane, or None if the program isn't installed.

    The program gets its full path, so tmux's own PATH doesn't matter. With
    `pause_on_fail` (default), a crash keeps the pane open until Enter; without it
    (for `caseback ask --wait`), the pane exits straight away so failures are detected.
    """
    finder = shutil.which if which is None else which
    path = finder(command[0]) if command else None
    if path is None:
        return None
    if not pause_on_fail:
        return _command_line(path, command[1:], exec_cmd=True)
    line = _command_line(path, command[1:])
    # 143, 129: stopped by SIGTERM (X) or SIGHUP; a crash or any other failure stays shown
    return f"{line} || {{ s=$?; case $s in 129|143) exit $s;; esac; echo; echo {FAILED}; read _; }}"


def move_into_tmux(
    argv: Sequence[str],
    run: Runner = run_tmux,
    exec_: Callable[[str, list[str]], object] = os.execvp,
    beside: Start | None = None,
    extra_env: Iterable[str] = (),
) -> bool:
    """Reopen caseback in a tmux window of its own, and take this terminal there.

    Used when caseback starts outside tmux while a tmux server is running, so that
    jumping can put a session beside it, and when you start a session from
    caseback outside tmux (`beside`: the session to start on its right; tmux is
    started if it isn't running). If caseback is already running in tmux, that
    window is reused, and an older version there is restarted as this one.
    Returns False, having changed nothing, if there is no tmux to move into;
    otherwise this process becomes `tmux attach` and never returns.
    """
    if not shutil.which("tmux"):
        return False
    session = latest_session(run)
    if session is None and beside is None:
        return False
    here = str(Path.cwd())
    caseback = [sys.executable, "-m", "caseback", *argv]  # several arguments: no shell
    env_args = passed_env((*BASE_ENV, *extra_env))
    own = None
    if session is None:
        cols, rows = shutil.get_terminal_size()
        made = run(
            ["new-session", "-d", "-x", str(cols), "-y", str(rows), "-n", WINDOW_NAME,
             "-c", start_dir(here), "-P", "-F", "#{pane_id}\t#{session_id}", *env_args, *caseback]
        )  # fmt: skip
        own, _, session = (made or "").strip().partition("\t")
    else:
        panes = run(["list-panes", "-s", "-t", session, "-F", f"#{{{MARK}}}\t#{{pane_id}}"]) or ""
        marks = (line.partition("\t") for line in panes.splitlines())
        running = [(pane, mark) for mark, _, pane in marks if mark]
        if running and run(["select-window", "-t", running[0][0]]) is not None:
            own, version = running[0]  # caseback is already running there
            if version != __version__:  # an older one: restart it as this one, in place
                run(["respawn-pane", "-k", "-t", own, "-c", start_dir(here), *env_args, *caseback])
        else:
            made = run(
                ["new-window", "-t", f"{session}:", "-n", WINDOW_NAME, "-c", start_dir(here),
                 "-P", "-F", "#{pane_id}", *env_args, *caseback]
            )  # fmt: skip
            own = (made or "").strip()
    if not (PANE_ID.fullmatch(own or "") and SESSION_ID.fullmatch(session or "")):
        return False
    run(["set-option", "-p", "-t", own, CAME_FROM_OUTSIDE, "1"])  # q takes you back out
    if beside is not None:
        tag_flags = (
            ["-P", "-F", "#{pane_id}"]
            if (beside.parent or beside.role or beside.team or beside.launch or beside.on_pane)
            else []
        )
        pane = (
            run(
                ["split-window", "-h", "-l", "50%", "-t", own, "-c", start_dir(beside.cwd),
                 *start_env(beside), *tag_flags, "sh", "-c", beside.line]
            )
            or ""
        ).strip()  # fmt: skip
        if PANE_ID.fullmatch(pane):
            beside.record(run, pane)
            if beside.parent and SESSION_KEY.fullmatch(beside.parent):
                run(["set-option", "-p", "-t", pane, PARENT_OPTION, beside.parent])
            if beside.role and ROLE_TAG.fullmatch(beside.role):
                run(["set-option", "-p", "-t", pane, ROLE_OPTION, beside.role])
            if beside.team and TEAM_ID.fullmatch(beside.team):
                run(["set-option", "-p", "-t", pane, TEAM_OPTION, beside.team])
            if beside.on_pane is not None:
                beside.on_pane(pane, run)
    exec_("tmux", ["tmux", "attach-session", "-t", session])
    return True
