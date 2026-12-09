"""The interactive full-screen view.

Besides drawing, it keeps the one piece of state a snapshot can't: which
sessions finished while you were watching and haven't been looked at since.
A session is marked done when it goes from busy to idle, and stops being done
when you select it, open it, press `x`, or it starts working again. A session
you are in through tmux is being looked at, so it is never marked done.
Nothing is saved, so a restart forgets them.

With tmux, Enter jumps into the selected session's pane (see `caseback.ui.tmux`).
While you are away, caseback keeps reading, and says on tmux's status line when
another session needs you or finishes.
"""

from __future__ import annotations

import os
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
import tty
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import Any

from caseback.model import Session, Snapshot, Status, WaitReason
from caseback.ui import theme as t
from caseback.ui.text import Painter, short_home
from caseback.ui.tmux import BACK_KEY_NAME, Tmux
from caseback.ui.view import WAIT_LABELS, Context, Frame, build

HELP = "↑↓ jk select   ⏎ details   o open folder   x clear done   g/G top/bottom   q quit"
HELP_TMUX = "↑↓ jk select   ⏎ jump in   space details   o open folder   x clear done   q quit"
FRAME_SECONDS = 0.25  # redraw rate; also how often keys are read
KEYS = {
    "A": "up", "B": "down", "H": "home", "F": "end", "5": "pgup", "6": "pgdn",
    "I": "focus", "O": "blur",  # the terminal or tmux pane gained or lost focus
}  # fmt: skip
SCREEN_ON = "\x1b[?1049h\x1b[?25l\x1b[?1004h"  # alternate screen, hide cursor, report focus
SCREEN_OFF = "\x1b[?1004l\x1b[?25h\x1b[?1049l"

Loader = Callable[[float], Snapshot]  # now -> everything to show


def read_keys(fd: int) -> list[str]:
    raw = os.read(fd, 64).decode(errors="ignore")
    keys, i = [], 0
    while i < len(raw):
        if raw.startswith("\x1b[", i) and i + 2 < len(raw):
            code = raw[i + 2]
            keys.append(KEYS.get(code, "?"))
            i += 4 if code in "56" else 3  # PgUp/PgDn end in "~"
        else:
            keys.append(raw[i])
            i += 1
    return keys


def open_folder(path: str) -> bool:
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    if not shutil.which(opener) or not Path(path).is_dir():
        return False
    subprocess.Popen([opener, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


class LiveView:
    def __init__(
        self,
        load: Loader,
        painter: Painter,
        *,
        interval: float,
        bell: bool,
        context_window: int,
        tmux: Tmux | None = None,
    ) -> None:
        self.load = load
        self.painter = painter
        self.interval = interval
        self.bell = bell
        self.context_window = context_window
        self.selected: str | None = None
        self.expanded: set[str] = set()
        self.scroll = 0
        self.flash = ""
        self.flash_until = 0.0
        self.snapshot = Snapshot(taken_at=0.0)
        self.done: set[str] = set()  # finished while watched, not looked at since
        self._last_status: dict[str, Status] = {}
        self.tmux = tmux
        self.jump_to: str | None = None  # set by a key, carried out by the main loop
        self.away: str | None = None  # the tmux client you went to a session with
        self.back_key = ""  # how to come back from there

    def say(self, message: str) -> None:
        self.flash, self.flash_until = message, time.time() + 4

    # ── data ────────────────────────────────────────────────────────────────
    @property
    def sessions(self) -> list[Session]:
        return self.snapshot.sessions

    def refresh(self, now: float) -> None:
        self.snapshot = self.load(now)
        viewed: set[str] = set()
        if self.tmux:
            self.tmux.refresh(self.sessions)
            viewed = self.tmux.viewed
        status = {s.key: s.status for s in self.sessions}
        before = self._last_status
        if self.bell and any(
            before.get(key) is Status.BUSY and st in (Status.IDLE, Status.WAITING)
            for key, st in status.items()
        ):
            sys.stdout.write("\a")
        # finished on its own; idle right after you answered it doesn't count
        finished = {
            k for k, st in status.items() if st is Status.IDLE and before.get(k) is Status.BUSY
        }
        started_waiting = {
            k for k, st in status.items()
            if st is Status.WAITING and k in before and before[k] is not Status.WAITING
        }  # fmt: skip
        self.done |= finished
        # a session you are in through tmux is being looked at
        self.done = {k for k in self.done if status.get(k) is Status.IDLE} - viewed
        self._last_status = status
        self.tell_away((finished | started_waiting) - viewed)

    def tell_away(self, keys: set[str]) -> None:
        """While you are in another session, say which ones now need you."""
        if not (keys and self.away and self.tmux) or self.tmux.caseback_on_screen:
            return  # caseback is in view, beside the session, so it says so itself
        parts = []
        for s in self.sessions:
            if s.key not in keys:
                continue
            if s.status is Status.WAITING:
                glyph, words = WAIT_LABELS[s.waiting_for or WaitReason.INPUT]
                parts.append(f"{glyph} {s.label}: {words}")
            else:
                parts.append(f"✓ {s.label}: done")
        if parts:
            message = "caseback  " + "  ·  ".join(parts) + f"  ({self.back_key} to go back)"
            self.tmux.tell(self.away, message)

    def back(self) -> None:
        """You are back from a session: start again at whoever needs you most."""
        self.away = None
        self.selected, self.scroll = None, 0

    def look_at(self, key: str | None) -> None:
        """The user has seen this session, so it is no longer waiting to be looked at."""
        self.done.discard(key or "")

    # ── input ───────────────────────────────────────────────────────────────
    def handle(self, key: str, frame: Frame, page: int) -> bool:
        """Apply one key press. Returns False to quit."""
        if key in ("q", "Q", "\x03"):
            return False
        order = frame.order
        if not order:
            return True
        idx = order.index(self.selected) if self.selected in order else 0
        before = self.selected
        if key in ("j", "down"):
            self.selected = order[min(idx + 1, len(order) - 1)]
        elif key in ("k", "up"):
            self.selected = order[max(idx - 1, 0)]
        elif key in ("g", "home"):
            self.selected, self.scroll = order[0], 0
        elif key in ("G", "end"):
            self.selected = order[-1]
        elif key == "pgdn":
            self.scroll += page
        elif key == "pgup":
            self.scroll = max(self.scroll - page, 0)
        elif key in ("\n", "\r") and self.selected:
            self.look_at(self.selected)
            if self.tmux and self.selected in self.tmux.panes:
                self.jump_to = self.selected
            else:
                self.expanded ^= {self.selected}
                if self.tmux and self.tmux.running:
                    self.say("that session isn't in a tmux pane, so here are its details")
        elif key == " " and self.selected:
            self.expanded ^= {self.selected}
            self.look_at(self.selected)
        elif key == "focus" and self.away:
            self.back()  # came back by tmux's own keys or the mouse
        elif key == "\x1b" and self.selected:
            self.expanded.discard(self.selected)
        elif key == "o" and self.selected:
            self.look_at(self.selected)
            session = next((s for s in self.sessions if s.key == self.selected), None)
            if session and open_folder(session.cwd):
                self.say(f"opened {short_home(session.cwd, str(Path.home()))}")
            else:
                self.say("can't open that folder here")
        elif key == "x":
            n, self.done = len(self.done), set()
            self.say(f"cleared {n} done" if n else "nothing marked done")
        if self.selected != before:
            self.look_at(self.selected)  # only a key press counts as looking
        return True

    # ── drawing ─────────────────────────────────────────────────────────────
    def draw(self, tick: int) -> tuple[Frame, int]:
        cols, rows = shutil.get_terminal_size((120, 40))
        ctx = Context(
            now=time.time(), width=cols - 1, home=str(Path.home()), painter=self.painter,
            tick=tick, context_window=self.context_window, selected=self.selected,
            expanded=self.expanded, done=frozenset(self.done),
        )  # fmt: skip
        frame = build(self.snapshot, ctx)
        if self.selected not in frame.order:
            self.selected = frame.order[0] if frame.order else None
        view = max(rows - len(frame.header) - 1, 3)

        # keep the selected card on screen (its top, if it is taller than the view)
        if self.selected in frame.spans:
            first, last = frame.spans[self.selected]
            if first < self.scroll:
                self.scroll = first
            elif last >= self.scroll + view:
                self.scroll = min(first, last - view + 1)
        self.scroll = max(0, min(self.scroll, max(len(frame.body) - view, 0)))
        visible = frame.body[self.scroll : self.scroll + view]
        visible += [""] * (view - len(visible))

        lines = frame.header + visible + [self.footer(cols, len(frame.body), view)]
        sys.stdout.write("\x1b[H" + "\x1b[K\n".join(lines) + "\x1b[K\x1b[J")
        sys.stdout.flush()
        return frame, view

    def footer(self, cols: int, total: int, view: int) -> str:
        p = self.painter
        where = ""
        if total > view:
            where = f"{self.scroll + 1}-{min(self.scroll + view, total)}/{total}"
        room = max(cols - 2 - (len(where) + 1 if where else 0), 0)
        flashing = self.flash and time.time() < self.flash_until
        help_line = HELP_TMUX if self.tmux and self.tmux.panes else HELP
        message = (self.flash, t.fg(222)) if flashing else (help_line, t.MUTED)
        text = " " + p.fit([message], room)  # cut to fit, never wrapped
        if where:
            text += " " + p.paint(where, t.MUTED)
        return text

    # ── jumping into a session ──────────────────────────────────────────────
    def jump(self, fd: int, saved: list[Any] | None) -> None:
        """Carry out a jump asked for by Enter: into the session's tmux pane."""
        key, self.jump_to = self.jump_to, None
        tmux = self.tmux
        if tmux is None or key is None or key not in tmux.panes:
            return
        prefix = tmux.prefix()
        if tmux.inside:
            client = tmux.beside(key)
            if client is None:
                self.say("couldn't bring that pane over")
                return
            self.away = client
            key_name = BACK_KEY_NAME if tmux.bind_back(client) else f"{prefix} ;"
            self.back_key = f"{key_name} or a click on caseback"
            tmux.tell(client, f"caseback: {self.back_key} comes back")
            return

        pane = tmux.show(key)
        if pane is None:
            self.say("couldn't find that pane in tmux")
            return
        # hand this terminal to tmux until you detach
        self.screen(on=False, fd=fd, saved=saved)
        self.away = tmux.tty
        bound = tmux.tty is not None and tmux.bind_back(tmux.tty)
        self.back_key = f"{BACK_KEY_NAME} or {prefix} d" if bound else f"{prefix} d"
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        quit_signal = signal.signal(signal.SIGQUIT, signal.SIG_DFL)  # tmux gets its own
        try:
            proc = subprocess.Popen(tmux.attach(pane), env=env)
        except OSError:
            self.screen(on=True, fd=fd, saved=saved)
            self.away = None
            self.say("couldn't start tmux")
            return
        finally:
            signal.signal(signal.SIGQUIT, quit_signal)
        told, next_refresh = False, time.time() + self.interval
        try:
            while True:
                try:
                    proc.wait(timeout=FRAME_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if not told and self.away:
                    told = tmux.tell(self.away, f"caseback: {self.back_key} comes back here")
                now = time.time()
                if now >= next_refresh:  # keep watching the others while you're away
                    self.refresh(now)
                    next_refresh = now + self.interval
        finally:
            if proc.poll() is None:
                proc.terminate()
            self.screen(on=True, fd=fd, saved=saved)
            self.look_at(key)
            self.back()
            self.refresh(time.time())

    def screen(self, *, on: bool, fd: int, saved: list[Any] | None) -> None:
        """Take over the terminal for the live view, or give it back."""
        if on:
            if saved is not None:
                tty.setcbreak(fd)
            sys.stdout.write(SCREEN_ON)
        else:
            sys.stdout.write(SCREEN_OFF)
            if saved is not None:
                termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        sys.stdout.flush()

    # ── loop ────────────────────────────────────────────────────────────────
    def run(self) -> None:
        fd = sys.stdin.fileno()
        interactive = sys.stdin.isatty()
        saved = termios.tcgetattr(fd) if interactive else None

        def on_term(signum: int, frame: FrameType | None) -> None:
            raise SystemExit(128 + signum)

        previous = signal.signal(signal.SIGTERM, on_term)
        # Ctrl-\\ is the way back from a session; pressed here, it mustn't quit caseback
        previous_quit = signal.signal(signal.SIGQUIT, signal.SIG_IGN)
        self.screen(on=True, fd=fd, saved=saved)
        try:
            tick, next_refresh = 0, 0.0
            while True:
                now = time.time()
                if now >= next_refresh:
                    self.refresh(now)
                    next_refresh = now + self.interval
                frame, view = self.draw(tick)
                tick += 1
                ready, _, _ = select.select(
                    [sys.stdin] if interactive else [], [], [], FRAME_SECONDS
                )
                if ready and not all(self.handle(k, frame, view) for k in read_keys(fd)):
                    return
                if self.jump_to:
                    self.jump(fd, saved)
                    next_refresh = time.time() + self.interval
        except KeyboardInterrupt:
            pass
        finally:
            self.screen(on=False, fd=fd, saved=saved)
            if self.tmux:
                self.tmux.unbind_back()
            signal.signal(signal.SIGTERM, previous)
            signal.signal(signal.SIGQUIT, previous_quit)
