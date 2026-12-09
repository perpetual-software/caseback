"""Jumping from the live view into the tmux pane a session runs in, and back.

A session's pane is found by its terminal: the agent's process and the pane
share a tty, so this works for any agent, however the session was started.

caseback never types into a pane. Where it runs decides what Enter does:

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

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from caseback.model import Session

Runner = Callable[[list[str]], "str | None"]
TtyReader = Callable[[list[int]], dict[int, str]]

PANE_ID = re.compile(r"%\d+")
TTY = re.compile(r"/dev/[\w/.-]+")
BACK_KEY = "C-\\"  # Ctrl-backslash: Claude Code leaves it to the terminal
BACK_KEY_NAME = "Ctrl-\\"
WINDOW_NAME = "caseback"
PASSED_ENV = ("CLAUDE_CONFIG_DIR", "NO_COLOR")  # settings tmux's own environment lacks
SESSION_ID = re.compile(r"\$\d+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
MESSAGE_MS = 6000  # how long a message stays on tmux's status line


def run_tmux(args: list[str]) -> str | None:
    """Run one tmux command; its output, or None if it failed or there is no server."""
    try:
        done = subprocess.run(
            ["tmux", *args], capture_output=True, text=True, timeout=3, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def ttys_of(pids: list[int]) -> dict[int, str]:
    """Each process's terminal, named as tmux names it (`/dev/ttys003`, `/dev/pts/3`)."""
    if not pids:
        return {}
    try:
        out = subprocess.run(
            ["ps", "-o", "pid=", "-o", "tty=", "-p", ",".join(str(p) for p in pids)],
            capture_output=True, text=True, timeout=3, check=False,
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
class Pane:
    id: str  # %3
    session: str  # $0, the tmux session the pane is in
    window: str  # @1
    tty: str


class Tmux:
    """What tmux knows about the sessions' terminals, refreshed with each snapshot."""

    def __init__(
        self,
        run: Runner = run_tmux,
        ttys: TtyReader = ttys_of,
        tty: str | None = None,
    ) -> None:
        self.run = run
        self.ttys = ttys
        self.tty = tty  # caseback's own terminal
        self.running = False  # a tmux server answered
        self.layout: dict[str, Pane] = {}  # every pane, by id
        self.zoomed: set[str] = set()  # windows showing one pane zoomed
        self.panes: dict[str, Pane] = {}  # session key -> its pane
        self.viewed: set[str] = set()  # session keys on your screen in tmux
        self.own: Pane | None = None  # caseback's own pane, when it runs inside tmux
        self.clients: dict[str, str] = {}  # client tty -> the pane it is in
        self.home: str | None = None  # the client you use caseback from
        self.staged: str | None = None  # the pane caseback put beside itself
        self.bound = False  # the back key is bound, by us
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
        fields = "#{pane_id}\t#{session_id}\t#{window_id}\t#{pane_tty}\t#{window_zoomed_flag}"
        listing = self.run(["list-panes", "-a", "-F", fields])
        self.running = listing is not None
        self.layout, self.zoomed = {}, set()
        by_tty: dict[str, Pane] = {}
        for line in (listing or "").splitlines():
            parts = line.split("\t")
            if len(parts) != 5 or not PANE_ID.fullmatch(parts[0]):
                continue
            if not SESSION_ID.fullmatch(parts[1]):
                continue
            pane = Pane(*parts[:4])
            self.layout[pane.id] = pane
            by_tty.setdefault(pane.tty, pane)
            if parts[4] == "1":
                self.zoomed.add(pane.window)
        self.own = by_tty.get(self.tty or "")
        live = [s for s in sessions if s.alive and s.pid > 0]
        ttys = self.ttys([s.pid for s in live]) if by_tty else {}
        self.panes = {s.key: by_tty[t] for s in live if (t := ttys.get(s.pid, "")) in by_tty}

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
                moved = self.run(["swap-pane", "-s", target.id, "-t", self.staged])
            else:
                moved = self.run(["join-pane", "-h", "-l", "50%", "-s", target.id, "-t", own.id])
            if moved is None:
                return None
            self.staged = target.id
        self.run(["select-pane", "-t", target.id])
        return client

    def bind_back(self, client: str) -> bool:
        """Make Ctrl-\\ take `client` back to caseback, unless the key is already yours.

        Every other client gets the key passed through, exactly as if unbound.
        """
        if not TTY.fullmatch(client):
            return False
        if not self.bound and self.run(["list-keys", "-T", "root", BACK_KEY]) is not None:
            return False  # you have bound it yourself: leave it alone
        own = self.own
        back = f"switch-client -t {own.id} ; select-pane -t {own.id}" if own else "detach-client"
        is_you = f"#{{==:#{{client_tty}},{client}}}"
        bound = self.run(
            ["bind-key", "-T", "root", BACK_KEY, "if-shell", "-F", is_you, back, "send-keys -H 1c"]
        )
        self.bound = self.bound or bound is not None
        return bound is not None

    def unbind_back(self) -> None:
        if self.bound:
            self.run(["unbind-key", "-T", "root", BACK_KEY])
            self.bound = False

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


def move_into_tmux(
    argv: Sequence[str],
    run: Runner = run_tmux,
    exec_: Callable[[str, list[str]], object] = os.execvp,
) -> bool:
    """Reopen caseback in a tmux window of its own, and take this terminal there.

    Used when caseback starts outside tmux while a tmux server is running, so that
    jumping can put a session beside it. A window already called "caseback" is
    reused. Returns False, and changes nothing, if there is no tmux to move into;
    otherwise this process becomes `tmux attach` and never returns.
    """
    if not shutil.which("tmux"):
        return False
    listing = run(["list-sessions", "-F", "#{session_last_attached}\t#{session_id}"])
    recent = []
    for line in (listing or "").splitlines():
        last, _, session = line.partition("\t")
        if SESSION_ID.fullmatch(session):
            recent.append((int(last) if last.isdigit() else 0, session))
    if not recent:
        return False
    session = max(recent)[1]  # the one you used last
    windows = run(["list-windows", "-t", session, "-F", "#{window_id}\t#{window_name}"]) or ""
    existing = [w for w, _, name in (ln.partition("\t") for ln in windows.splitlines())
                if name == WINDOW_NAME]  # fmt: skip
    if existing:
        moved = run(["select-window", "-t", existing[0]])
    else:
        env = [
            arg
            for name in PASSED_ENV
            if (value := os.environ.get(name))
            for arg in ("-e", f"{name}={value}")
        ]
        command = [sys.executable, "-m", "caseback", *argv]
        moved = run(
            [
                "new-window",
                "-t",
                f"{session}:",
                "-n",
                WINDOW_NAME,
                "-c",
                str(Path.cwd()),
                *env,
                *command,
            ]
        )
    if moved is None:
        return False
    exec_("tmux", ["tmux", "attach-session", "-t", session])
    return True
