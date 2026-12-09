"""Jumping from the live view into the tmux pane a session runs in, and back.

A session's pane is found by its terminal: the agent's process and the pane
share a tty, so this works for any agent, however the session was started.

caseback never types into a pane. It selects the pane, zooms it to fill its
window, and then either attaches your terminal to tmux (when caseback runs
outside tmux; detaching with Ctrl-b d brings you back) or switches your tmux
client to it (when caseback runs in a pane itself).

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
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from caseback.model import Session

Runner = Callable[[list[str]], "str | None"]
TtyReader = Callable[[list[int]], dict[int, str]]

PANE_ID = re.compile(r"%\d+")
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
        self.panes: dict[str, Pane] = {}  # session key -> its pane
        self.viewed: set[str] = set()  # session keys you are looking at in tmux
        self.own: Pane | None = None  # caseback's own pane, when it runs inside tmux
        self.clients: dict[str, str] = {}  # client tty -> the pane it shows
        self.home: str | None = None  # the client you use caseback from
        self._prefix = ""

    @classmethod
    def find(cls) -> Tmux | None:
        """A Tmux, if tmux is installed and caseback has a terminal of its own."""
        tty = own_tty()
        if not shutil.which("tmux") or tty is None:
            return None
        return cls(tty=tty)

    @property
    def inside(self) -> bool:
        return self.own is not None

    def refresh(self, sessions: Iterable[Session]) -> None:
        listing = self.run(
            ["list-panes", "-a", "-F", "#{pane_id}\t#{session_id}\t#{window_id}\t#{pane_tty}"]
        )
        self.running = listing is not None
        by_tty: dict[str, Pane] = {}
        for line in (listing or "").splitlines():
            parts = line.split("\t")
            if len(parts) == 4 and PANE_ID.fullmatch(parts[0]) and SESSION_ID.fullmatch(parts[1]):
                by_tty.setdefault(parts[3], Pane(*parts))
        self.own = by_tty.get(self.tty or "")
        live = [s for s in sessions if s.alive and s.pid > 0]
        ttys = self.ttys([s.pid for s in live]) if by_tty else {}
        self.panes = {s.key: by_tty[t] for s in live if (t := ttys.get(s.pid, "")) in by_tty}

        clients = self.run(["list-clients", "-F", "#{client_tty}\t#{pane_id}"]) if by_tty else None
        self.clients = {}
        for line in (clients or "").splitlines():
            client, _, pane = line.partition("\t")
            if client and PANE_ID.fullmatch(pane):
                self.clients[client] = pane
        # Only your own client counts as looking, never another terminal attached to
        # the same server. Outside tmux, caseback's terminal is a client only while you
        # are in a session; inside, it is the client last seen showing caseback.
        if self.own is None:
            self.home = self.tty
        else:
            self.home = next((c for c, p in self.clients.items() if p == self.own.id), self.home)
        looking_at = self.clients.get(self.home or "")
        self.viewed = {key for key, pane in self.panes.items() if pane.id == looking_at}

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

    def switch(self, key: str) -> str | None:
        """From inside tmux, move the client showing caseback to the session's pane.

        Returns that client, or None if it couldn't.
        """
        client = self.home if self.own and self.home in self.clients else None
        pane = self.show(key)
        if pane is None or client is None:
            return None
        if self.run(["switch-client", "-c", client, "-t", pane.id]) is None:
            return None
        return client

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
