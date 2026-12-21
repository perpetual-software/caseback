"""The interactive full-screen view.

Besides drawing, it keeps the one piece of state a snapshot can't: which
sessions finished while you were watching and haven't been looked at since.
A session is marked done when it goes from working (busy or watching) to idle, and stops being done
when you select it, open it, press `x`, or it starts working again. A session
you are in through tmux is being looked at, so it is never marked done.
Nothing is saved, so a restart forgets them.

With tmux, Enter jumps into the selected session's pane (see `caseback.ui.tmux`).
While you are away, caseback keeps reading, and says on tmux's status line when
another session needs you or finishes. `n` and `r` start a session, new or picked
up from the past, in a tmux pane of its own (see `caseback.launch`). `X` closes a
session and `R` restarts it in its pane, each after a `y`.
"""

from __future__ import annotations

import contextlib
import copy
import os
import secrets
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import termios
import textwrap
import threading
import time
import tty
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType
from typing import Any

from caseback import config, gitdiff, learning, restore, route, tasks, teams, usage, worktrees
from caseback.agents.base import MAX_PROMPT_BYTES, clean_prompt, prompt_too_large
from caseback.agents.io import lock_file, read_json, write_json_atomic
from caseback.agents.process import memory, pid_alive
from caseback.launch import Choice, Launcher, TeamLaunchSpec
from caseback.model import (
    LimitWindow,
    Session,
    Snapshot,
    Status,
    WaitReason,
    matches,
    sort_sessions,
)
from caseback.ui import theme as t
from caseback.ui.messages import Messages
from caseback.ui.text import Painter, Seg, clean, duration, short_home, size, width
from caseback.ui.tmux import BACK_KEY_NAME, Pane, Start, Tmux, shell_line
from caseback.ui.view import WAIT_LABELS, Context, Frame, TeamGroup, build

HELP_WIDE = (
    "↑↓ jk select   ⏎ details   c compact   / filter   o open   x clear done   ? help   q quit"
)
HELP_NARROW = "↑↓ select  ⏎ details  c compact  / filter  ? help  q quit"
HELP_TMUX_WIDE = (
    "↑↓ select   ⏎ jump in   n new   r resume   space details"
    "   c compact   / filter   ? help   q quit"
)
HELP_TMUX_NARROW = "⏎ jump in  n new  r resume  c compact  / filter  ? help  q quit"
HELP_PICK = "type to filter   ↑↓/^N^P select   ⏎ start   esc back/cancel"
HELP_MODEL = "↑↓ select, or type a model's name   ⏎ choose   esc back"
HELP_NAME = "type a name, or leave it empty   ⏎ start   esc back"
HELP_FOLDERS = "⏎ start in it   → open   ← up   type to filter   ^R recent folders   esc cancel"
HELP_RECENT = "⏎ start in it   → open   type to filter   ^R browse folders   esc cancel"
HELP_FILTER = "type to filter sessions   ⏎ keep   esc clear"
HELP_ASK = "⏎ start   Tab role   Ctrl-T strategy   ↑↓/^N^P provider   esc cancel"
FRAME_SECONDS = 0.25  # spinner rate; also poll granularity
SORT_DELAY = 2.0  # confirm brief busy/waiting flips before moving cards
HOLD_SECONDS = 20  # after a key press, the cards keep their order this long
KEYS = {
    "A": "up", "B": "down", "C": "right", "D": "left",
    "H": "home", "F": "end", "5": "pgup", "6": "pgdn",
    "I": "focus", "O": "blur",  # the terminal or tmux pane gained or lost focus
    "200": "paste_start", "201": "paste_end",  # bracketed paste delimiters
}  # fmt: skip
SS3_KEYS = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end"}
QUIET_REDRAW_SECONDS = 60
SCREEN_ON = "\x1b[?1049h\x1b[?25l\x1b[?1004h\x1b[?2004h"  # alt screen, no cursor, focus, paste
SCREEN_OFF = "\x1b[?2004l\x1b[?1004l\x1b[?25h\x1b[?1049l"

Loader = Callable[[float], Snapshot]  # now -> everything to show
WORKING = (Status.BUSY, Status.WATCHING)  # going from these to idle is finishing
Closer = Callable[[Session], "str | None"]  # ends a session; None once asked, else why not
# the command that brings a session back, and the variables it keeps; None if none
# how to start a session again (command, environment), why not, or None if its agent can't
Restarter = Callable[[Session], "tuple[list[str], tuple[str, ...]] | str | None"]
# how to start a session a restart ended again: (command, env names), or None
Reopener = Callable[[restore.Kept], "tuple[list[str], tuple[str, ...]] | None"]
CLOSE_IDLE = "\0idle"  # what D asks about, in place of a session's key
CLOSE_WAIT_SECONDS = 8  # how long a closed session has to go before caseback says so
Mover = Callable[[Start], bool]  # moves caseback into tmux with a session beside it

HELP_ROWS: tuple[tuple[str, str], ...] = (
    ("↑ ↓ / j k", "select session (← → / h l in 2-column view)"),
    ("PgUp / PgDn", "jump one screen of sessions up or down"),
    ("g / G", "go to the first or last session"),
    ("Tab", "go to the next session that needs you (waiting or done)"),
    ("Enter", "jump into session (tmux), or toggle details"),
    ("Space", "toggle session details (uncommitted, edited files, recent)"),
    ("Ctrl-L", "redraw the whole screen"),
    ("Ctrl-\\", "return from a session; on caseback, widen or split again"),
    ("n / r", "new session (folder, agent, model, name), or resume one (tmux)"),
    ("a / H", "ask with best provider, or second opinion on selected (tmux)"),
    ("m / M", "message the selected session / recent messages and replies"),
    ("U", "usage trends, estimates and Auto choices"),
    ("Ctrl-T", "cycle strategy in Auto, a or H"),
    ("Ctrl-E", "toggle Team mode in Auto or a (when [teams] enabled)"),
    ("Ctrl-G in a", "switch between this folder and a new Git worktree"),
    ("A", "review and approve or deny pending team delegations"),
    ("B", "show the selected team's project task board"),
    ("→ ← in n", "open a folder, or go up; Ctrl-R for recent folders"),
    ("c", "toggle compact 3-line cards"),
    ("/", "filter by title, folder, branch, agent, model, status or action"),
    ("o", "open the selected session's folder"),
    ("x", "clear all done marks"),
    ("D", "close every idle session you've seen, after asking"),
    ("u", "reopen the sessions a restart ended (tmux)"),
    ("X", "close the selected session (asks first; r brings it back)"),
    ("R", "restart the session, onto any newer version (tmux; asks first)"),
    ("Esc", "close details, filter, help, a/H; in n and r, go back or cancel"),
    ("?", "show or hide this key reference"),
    ("q", "quit caseback"),
)


@dataclass(frozen=True)
class Restarting:
    """A session being restarted: closed, then started again in its pane."""

    label: str
    pid: int  # its process before, which has to go first
    pane: str  # the tmux pane it runs in
    start: Start  # what brings it back
    slow: float  # if it is still running then, say so (once): it restarts when it ends


@dataclass
class Picker:
    """A list to start a session from, narrowed by what you type."""

    title: str
    choices: list[Choice]
    typed: str = ""
    index: int = 0
    top: int = 0
    browse: Callable[[str], list[Choice]] | None = None  # folders for a typed path
    then: Callable[[Choice], list[Choice]] | None = None  # what to choose next, if more than one
    parent: Picker | None = None  # step back to this picker on Esc
    load: Callable[[], list[Choice]] | None = None  # choices that can change while open
    typed_choice: Callable[[str], Choice] | None = None  # what you typed can be chosen too
    typed_first: bool = False

    @property
    def browsing(self) -> bool:
        return self.browse is not None and self.typed.startswith(("/", "~", "."))

    @property
    def shown(self) -> list[Choice]:
        if self.browse is not None and self.browsing:
            return self.browse(self.typed)
        words = self.typed.lower().split()
        choices = self.load() if self.load is not None else self.choices
        shown = [c for c in choices if all(w in f"{c.label} {c.detail}".lower() for w in words)]
        typed = self.typed.strip()
        if self.typed_choice is None or not typed:
            return shown
        own = self.typed_choice(typed)
        if any((c.model, c.name) == (own.model, own.name) for c in shown):
            return shown  # already there
        return [own, *shown] if self.typed_first else [*shown, own]


READ_BYTES = 4096
READ_AHEAD_SECONDS = 0.05  # how long to wait for the rest of a sequence a read cut in two


def _cut_short(data: bytes) -> bool:
    """True if `data` ends partway through an escape sequence or a UTF-8 character, as
    a read of a long paste can (`\x1b[20` and `1~`, say)."""
    esc = data.rfind(b"\x1b", max(len(data) - 16, 0))
    if esc != -1:
        tail = data[esc + 1 :]
        if tail in (b"", b"O"):
            return True  # a lone Esc reads the same, and costs one short wait
        if tail[:1] == b"[" and all(c in b"0123456789;" for c in tail[1:]):
            return True
    return _utf8_cut_short(data)


def _utf8_cut_short(data: bytes) -> bool:
    """True if `data` ends before its last UTF-8 character does."""
    for back in range(1, min(4, len(data)) + 1):  # back to the last character's first byte
        b = data[-back]
        if b & 0xC0 != 0x80:
            length = (
                2 if b >> 5 == 0b110 else 3 if b >> 4 == 0b1110 else 4 if b >> 3 == 0b11110 else 1
            )
            return back < length
    return False


def read_keys(fd: int) -> list[str]:
    data = os.read(fd, READ_BYTES)
    for _ in range(8):  # a sequence is short: a few reads finish it, or it never comes
        if not (data and _cut_short(data)):
            break
        if not select.select([fd], [], [], READ_AHEAD_SECONDS)[0]:
            break
        more = os.read(fd, READ_BYTES)
        if not more:
            break
        data += more
    raw = data.decode(errors="ignore")
    keys, i = [], 0
    while i < len(raw):
        if raw.startswith("\x1b[", i) and i + 2 < len(raw):
            j = i + 2
            while j < len(raw) - 1 and (raw[j].isdigit() or raw[j] == ";"):
                j += 1  # parameters, as in PgUp "5~" or Ctrl-Right "1;5C"
            code = raw[i + 2 : j] if raw[j] == "~" else raw[i + 2 : j + 1]
            keys.append(KEYS.get(code, "unknown"))  # never typed into the picker
            i = j + 1
        elif raw.startswith("\x1bO", i) and i + 2 < len(raw):
            # SS3 cursor sequences emitted by some terminals/tmux in application mode
            keys.append(SS3_KEYS.get(raw[i + 2], "unknown"))
            i += 3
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


@dataclass
class AskBox:
    """The Auto, `a` (smart ask) and `H` (second opinion / handoff) overlay."""

    title: str
    cwd: str
    roles: tuple[str, ...]
    role_index: int = 0
    prompt: str = ""
    exclude_agents: frozenset[str] = frozenset()
    parent: str = ""
    override: tuple[str, str] | None = None  # stays put when scores change
    worktree: bool = False
    recipient: Session | None = None
    back: Picker | None = None  # Auto returns to the provider list on Escape
    strategy: str = ""
    suggested: tuple[str, str] | None = None
    project: str = ""
    preview: tuple[str, str] | None = None  # provider and model last shown
    team_mode: bool = False  # Ctrl-E in Auto or a: start a Caseback Team Lead

    def choice_index(self, options: list[route.RouteCandidate]) -> int:
        if self.override is None:
            return 0
        return next((i for i, c in enumerate(options) if (c.agent, c.model) == self.override), -1)

    @property
    def role(self) -> str:
        return self.roles[self.role_index % len(self.roles)] if self.roles else "default"


def _handoff_brief(session: Session, changes: gitdiff.Changes | None) -> str:
    """Pre-filled prompt for `H`: review the selected session's uncommitted work or recap."""
    folder = Path(session.cwd).name or session.cwd
    if changes is not None and (changes.files or changes.new):
        parts: list[str] = []
        if changes.files:
            n = len(changes.files)
            parts.append(f"{n} file{'s' if n != 1 else ''} +{changes.added} -{changes.removed}")
        if changes.new:
            parts.append(f"{len(changes.new)} new")
        branch = session.activity.git_branch if session.activity else ""
        on_branch = f" on {clean(branch)}" if branch and branch != "HEAD" else ""
        return (
            f"Review the uncommitted changes in {folder}{on_branch} ({', '.join(parts)}) "
            "for bugs, edge cases, and regressions."
        )
    if session.activity and session.activity.recap:
        return f"Give a second opinion on {clean(session.label)}: {clean(session.activity.recap)}"
    return (
        f"Review the recent work on {clean(session.label)} in {folder} "
        "for bugs, edge cases, and regressions."
    )


def _trim_word(text: str) -> str:
    """Delete back to the previous space or path separator (Ctrl-W)."""
    trimmed = text.rstrip(" /")
    if not trimmed:
        return ""
    cut = max(trimmed.rfind(" "), trimmed.rfind("/"))
    return trimmed[: cut + 1] if cut >= 0 else ""


def load_marks(path: Path | None) -> set[str]:
    """The done marks kept from the last run (each checked against the sessions on the
    first look: only ones still idle stay marked)."""
    data = read_json(path) if path is not None else None
    marks = data.get("done") if isinstance(data, dict) else None
    if not isinstance(marks, list):
        return set()
    return {m for m in marks if isinstance(m, str) and len(m) < 256}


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
        launcher: Launcher | None = None,
        move: Mover | None = None,
        no_tmux: str = "needs tmux",  # why jumping and starting are off, when they are
        compact: bool = False,
        animate: bool = True,
        close: Closer | None = None,
        restart: Restarter | None = None,
        marks: Path | None = None,  # where done marks are kept between runs; None: not kept
        running: Path | None = None,  # where running sessions are kept, to reopen after a restart
        reopen: Reopener | None = None,
        only_agents: Collection[str] | None = None,  # set by -a: preserve other agents' cache
        git: bool = False,  # read open sessions' uncommitted changes with git
        routing_config: config.RoutingConfig | None = None,
        usage_report: Callable[[float, int], usage.Report] | None = None,
    ) -> None:
        self.load = load
        self.marks = marks
        self.running_file, self.reopen = running, reopen
        self.only_agents = frozenset(only_agents) if only_agents is not None else None
        self.routing_config = routing_config or config.RoutingConfig()
        self.observer = learning.Observer() if self.routing_config.learn else None
        self._usage_worker: ThreadPoolExecutor | None = None
        self.usage_report = usage_report or (usage.report if self.observer else None)
        self.usage: usage.Report | None = None
        self.usage_scroll = 0
        self.git = gitdiff.Watcher() if git else None
        self.saved = restore.load(running)  # the sessions last seen running, and any lost
        self._lost_checked = False
        self.close = close  # None: closing sessions is off (--demo)
        self.restart = restart  # None: restarting sessions is off (--demo)
        self.pid_alive = pid_alive  # whether a session's process is still there
        self.memory = memory  # each process's memory, for closing idle sessions together
        self._idle: list[tuple[str, int, float]] = []  # D asked about: (key, pid, started)
        self._idle_memory = 0
        self.confirming: str | None = None  # the session X or R asked about
        self.action = "close"  # what the question asks to do: "close" or "restart"
        self.restarting: dict[str, Restarting] = {}  # key -> the restart under way
        self._asked: tuple[int, float] = (0, 0.0)  # its process when asked: pid, start
        self._question_shown = False  # no answer counts before the question is on screen
        self.closing: dict[str, tuple[str, float]] = {}  # key -> (label, give up at)
        self.painter = painter
        self.interval = interval
        self.bell = bell
        self._limit_reports: dict[tuple[str, str], tuple[float, LimitWindow]] = {}
        self.context_window = context_window
        self.selected: str | None = None
        self.expanded: set[str] = set()
        self.scroll = 0
        self.flash = ""
        self.flash_until = 0.0
        self.snapshot = Snapshot(taken_at=0.0)
        self.done: set[str] = {
            k for k in load_marks(marks) if self._in_scope(k.partition(":")[0])
        }  # finished while watched, not looked at since
        self._saved_marks = frozenset(self.done)
        self.blurred = False  # the terminal says you've looked elsewhere
        self.news: dict[str, str] = {}  # what happened while you weren't looking: key -> what
        self._last_status: dict[str, Status] = {}
        self._pending_order: dict[str, tuple[Status, float, float]] = {}
        self._screen_size = (0, 0)
        self._screen_lines: list[str] = []
        self.tmux = tmux
        self.jump_to: str | None = None  # set by a key, carried out by the main loop
        self.away: str | None = None  # the tmux client you went to a session with
        self.back_key = ""  # how to come back from there
        self.launcher = launcher
        self.move = move  # None: start sessions in tmux without moving caseback there
        self.picker: Picker | None = None
        self.ask_box: AskBox | None = None
        self.messages = Messages()
        self.board_folder = ""
        self.board_rows: list[tasks.Task] = []
        self.board_scroll = 0
        self._pending_approvals: list[teams.ApprovalRequest] = []
        self.approval: teams.ApprovalRequest | None = None
        self.approval_scroll = 0
        self._approval_shown = False
        self._approval_prompt_visible = False
        self._consumer_id = secrets.token_hex(8)
        self.start_with: Choice | None = None  # set by the picker, carried out by the main loop
        self.order: list[str] = []  # the order the cards were last drawn in
        self.hold_until = 0.0  # keep that order until then, so cards don't move as you browse
        self.hinted = False  # said how to come back, after being reopened beside a session
        self.no_tmux = no_tmux
        self.told_no_tmux = False  # said once why Enter shows details
        self.compact = compact
        self.animate = animate
        self.show_help = False
        self.filtering = False
        self.filter_text = ""
        self._pasting = False
        self._dirty = True
        self._resized = False
        self._fetch_lock = threading.Lock()
        self._load_lock = threading.Lock()  # one load at a time: adapters aren't thread-safe
        self._shown: object = None  # what the last snapshot showed
        self._quiet_until = 0.0  # without animation, when to redraw even with no news
        self._fetched: Snapshot | None = None
        self._fetch_thread: threading.Thread | None = None

    def say(self, message: str) -> None:
        self.flash, self.flash_until = message, time.time() + 4
        self._dirty = True

    # ── data ────────────────────────────────────────────────────────────────
    @property
    def sessions(self) -> list[Session]:
        return self.snapshot.sessions

    def refresh(self, now: float) -> None:
        with self._load_lock:  # waits for a background load, then makes it out of date
            snap = self._load(now)
            with self._fetch_lock:
                self._fetched = None
        self._apply_snapshot(snap)

    def _load(self, now: float) -> Snapshot:
        """A snapshot of our own: adapters keep updating the objects they return, and
        the screen mustn't be drawn from them while a background load changes them."""
        return copy.deepcopy(self.load(now))

    def _start_async_refresh(self, now: float) -> None:
        """Fetch the next snapshot on a worker thread so slow adapters never stall keys."""
        if self.observer and not self._usage_worker:
            self._usage_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="usage")
        if self._fetch_thread is not None and self._fetch_thread.is_alive():
            return

        def worker() -> None:
            with self._load_lock:  # handed over before the lock goes: refresh() then drops it
                snap = self._load(now)
                with self._fetch_lock:
                    self._fetched = snap

        self._fetch_thread = threading.Thread(target=worker, daemon=True)
        self._fetch_thread.start()

    def finish_loading(self, timeout: float = 10) -> None:
        """Let a background load end before caseback does, so it can't leave a private
        copy of an agent's database behind."""
        if self._fetch_thread is not None:
            self._fetch_thread.join(timeout)
        if self._usage_worker:
            self._usage_worker.shutdown()
            self._usage_worker = None

    def _consume_async_refresh(self) -> bool:
        with self._fetch_lock:
            snap, self._fetched = self._fetched, None
        if snap is None:
            return False
        self._apply_snapshot(snap)
        return True

    def _limit_resets(self, snap: Snapshot) -> list[str]:
        resets = []
        for limits in snap.limits:
            for window in limits.alert_windows or limits.windows:
                key = (limits.agent, window.label)
                previous = self._limit_reports.get(key)
                if limits.captured_at <= 0 or (previous and limits.captured_at <= previous[0]):
                    continue
                self._limit_reports[key] = (limits.captured_at, window)
                if previous is None:
                    continue
                _, old = previous
                if (
                    old.used_percent >= 100
                    and 0 <= window.used_percent < 100
                    and 0 < old.resets_at <= limits.captured_at
                    and (not window.resets_at or window.resets_at > limits.captured_at)
                ):
                    resets.append(f"{clean(limits.agent_name)} {clean(window.label)} limit reset")
        return resets

    def _update_order(self, snap: Snapshot) -> None:
        """Delay only a card's rank. Actions, alerts and text use the current status.

        Require another observation so the timer can't move a card just
        before a refresh reverses the change. Slow polling already filters
        brief flips, so don't make those users wait another interval.
        """
        if self.interval > SORT_DELAY:
            return
        before = {s.key: s for s in self.sessions}
        pending = {}
        for s in snap.sessions:
            old = before.get(s.key)
            if not old or old.pid != s.pid or old.started_at != s.started_at:
                continue
            if s.status != old.status:
                if s.key not in self._pending_order and {s.status, old.status} == {
                    Status.BUSY,
                    Status.WAITING,
                }:
                    pending[s.key] = (old.status, old.status_since, snap.taken_at)
            elif s.key in self._pending_order:
                prior = self._pending_order[s.key]
                if snap.taken_at - prior[2] < SORT_DELAY:
                    pending[s.key] = prior
        if self._pending_order != pending:
            self._pending_order = pending
            self._dirty = True

    def _apply_snapshot(self, snap: Snapshot) -> None:
        self._update_order(snap)
        self.snapshot = snap
        viewed: set[str] = set()
        if self.tmux:
            self.tmux.refresh(self.sessions)
            viewed = self.tmux.viewed
            self._sync_team_leads()
        self._refresh_approvals(time.time())
        if self.observer:
            tags = dict(self.tmux.launches) if self.tmux else {}
            team_tags = dict(self.tmux.teams) if self.tmux else {}
            args: tuple[object, ...] = (snap, tags, team_tags) if team_tags else (snap, tags)
            if self._usage_worker:
                # Keep snapshots ordered and SQLite commits off the keyboard loop.
                self._usage_worker.submit(self.observer.observe, *args)  # type: ignore[arg-type]
            elif team_tags:
                self.observer.observe(snap, tags, team_tags)
            else:
                self.observer.observe(snap, tags)
        status = {s.key: s.status for s in self.sessions}
        before = self._last_status
        resets = self._limit_resets(snap) if self.bell else []
        if resets:
            self.say(", ".join(resets))
        if self.bell and (
            resets
            or any(
                before.get(key) in WORKING and st in (Status.IDLE, Status.WAITING)
                for key, st in status.items()
            )
        ):
            sys.stdout.write("\a")
        # finished on its own; idle right after you answered it doesn't count
        finished = {k for k, st in status.items() if st is Status.IDLE and before.get(k) in WORKING}
        started_waiting = {
            k for k, st in status.items()
            if st is Status.WAITING and k in before and before[k] is not Status.WAITING
        }  # fmt: skip
        self.done |= finished
        # a session you are in through tmux is being looked at
        self.done = {k for k in self.done if status.get(k) is Status.IDLE} - viewed
        if not self.looking():
            for k in finished - viewed:
                self.news[k] = "finished"
            for k in started_waiting - viewed:
                self.news[k] = "needs you"
        self._last_status = status
        self.save_marks()
        self.keep_running(snap.taken_at)
        self.settle_in()
        self.tell_away((finished | started_waiting) - viewed)
        self._check_closing()
        if self.confirming not in (None, CLOSE_IDLE) and not any(
            s.key == self.confirming and s.alive for s in self.sessions
        ):
            self.cancel_question("that session ended")
        # without animation, redraw only for news (and now and then, so times move on)
        shown = (snap.sessions, snap.limits, snap.problems, snap.watching)
        now = time.time()
        if self.animate or shown != self._shown or now >= self._quiet_until:
            self._dirty = True
            self._quiet_until = now + QUIET_REDRAW_SECONDS
        self._shown = shown

    def settle_in(self) -> None:
        """Inside tmux, the back key works from the start, and you are away whenever
        your client shows another pane, however you got there (caseback may have
        been reopened with a session already beside it)."""
        tmux = self.tmux
        if tmux is None or tmux.own is None or tmux.home is None:
            return
        if tmux.bound_for != tmux.home and tmux.bind_back(tmux.home):
            self.back_key = f"{BACK_KEY_NAME} or a click on caseback"
        showing = tmux.clients.get(tmux.home)
        if showing is not None and showing != tmux.own.id and self.away is None:
            self.away = tmux.home
            if self.back_key and not self.hinted:
                self.hinted = tmux.tell(tmux.home, f"caseback: {self.back_key} comes back")

    def tell_away(self, keys: set[str]) -> None:
        """While you are in another session, say which ones now need you."""
        if not (keys and self.away and self.tmux) or self.tmux.caseback_on_screen:
            return  # caseback is in view, beside the session, so it says so itself
        parts = []
        several = len({s.agent for s in self.sessions}) > 1
        for s in self.sessions:
            if s.key not in keys:
                continue
            label = f"{s.label} ({s.agent_name})" if several else s.label
            if s.status is Status.WAITING:
                glyph, words = WAIT_LABELS[s.waiting_for or WaitReason.INPUT]
                parts.append(f"{glyph} {label}: {words}")
            else:
                parts.append(f"✓ {label}: done")
        if parts:
            message = "caseback  " + "  ·  ".join(parts) + f"  ({self.back_key} to go back)"
            self.tmux.tell(self.away, message)

    def back(self, key: str | None = None) -> None:
        """You are back from a session: it stays selected (the one you jumped to, or the
        one beside caseback), among cards sorted afresh, whoever needs you most first."""
        self.cancel_question()  # asked before you went: ask again if you still want to
        self.away = None
        self.selected, self.scroll = key or self.beside(), 0  # gone: the top one
        self.hold_until = 0.0
        self._pending_order.clear()
        self._dirty = True
        self.tell_news()

    def looking(self) -> bool:
        """Whether you can see caseback: not in another session or window, unless
        caseback is on screen beside it."""
        if self.tmux is not None and self.away and self.tmux.caseback_on_screen:
            return True
        return not self.away and not self.blurred

    def tell_news(self) -> None:
        """Back from elsewhere: say what happened meanwhile, in one line."""
        news, self.news = self.news, {}
        labels = {s.key: clean(s.label) for s in self.sessions}
        told = [f"{labels[k]} {what}" for k, what in news.items() if k in labels]
        if not told:
            return
        more = f", +{len(told) - 2} more" if len(told) > 2 else ""
        self.say("while you were away: " + ", ".join(told[:2]) + more)

    def _in_scope(self, agent: str) -> bool:
        return self.only_agents is None or agent in self.only_agents

    def _lost(self) -> tuple[restore.Kept, ...]:
        """Lost sessions this view is watching, offered for `u`."""
        return tuple(k for k in self.saved.lost if self._in_scope(k.agent))

    def _save_running(
        self,
        now: float,
        mine: tuple[restore.Kept, ...],
        my_running_at: dict[str, float],
        my_lost: tuple[restore.Kept, ...],
        my_lost_since: dict[str, float],
    ) -> None:
        def merge(base: restore.Saved) -> restore.Saved:
            if self.only_agents is not None:
                # merge against disk under the file lock so concurrent filtered dashboards
                # don't overwrite each other
                other_running = tuple(k for k in base.running if not self._in_scope(k.agent))
                other_lost = tuple(k for k in base.lost if not self._in_scope(k.agent))
                other_running_at = {
                    k.key: base.running_at.get(k.key) or base.saved_at for k in other_running
                }
                other_lost_since = {
                    k.key: base.lost_since.get(k.key) or base.lost_at for k in other_lost
                }
            else:
                other_running, other_lost = (), ()
                other_running_at, other_lost_since = {}, {}
            running = mine + other_running
            lost = my_lost + other_lost
            running_at = {k: v for k, v in {**other_running_at, **my_running_at}.items() if v > 0}
            lost_since = {k: v for k, v in {**other_lost_since, **my_lost_since}.items() if v > 0}
            lost_at = max(lost_since.values(), default=0.0)
            return restore.Saved(now, running, lost, lost_at, running_at, lost_since)

        self.saved = restore.update(self.running_file, merge)

    def keep_running(self, now: float) -> None:
        """Note the sessions running now that could be started again, and on the first
        look, which ones last seen running a restart has ended since."""
        if self.running_file is None or self.reopen is None or self.snapshot.unread:
            return  # an agent that couldn't be read would look as if its sessions had gone
        alive = {s.key for s in self.sessions if s.alive}
        before_lost = self.saved.lost
        if not self._lost_checked:
            self._lost_checked = True
            tmux_started = self.tmux.server_started() if self.tmux else None
            self.saved = restore.lost(
                self.saved,
                alive,
                now=now,
                booted=restore.booted_at(),
                tmux_started=tmux_started,
                only_agents=self.only_agents,
            )
        old = self.saved
        old_mine = tuple(k for k in old.running if self._in_scope(k.agent))
        old_my_lost = tuple(k for k in before_lost if self._in_scope(k.agent))
        panes = self.tmux.panes if self.tmux else {}
        mine = tuple(
            restore.Kept(
                s.agent,
                s.session_id,
                s.cwd,
                clean(s.label),
                in_tmux=s.key in panes,
                # Codex/agy started read-only, or Claude in plan mode
                read_only=s.read_only
                or (s.activity is not None and s.activity.permission_mode == "plan"),
            )
            for s in self.sessions
            # one an app started (the desktop app, an IDE) is the app's to reopen
            if s.alive
            and s.session_id
            and s.entrypoint in ("", "cli", "terminal")
            and self._restartable(s)
        )
        my_lost = tuple(k for k in old.lost if self._in_scope(k.agent) and k.key not in alive)
        stale = now - old.saved_at >= restore.SAVE_EVERY_SECONDS
        if mine != old_mine or my_lost != old_my_lost or stale:
            my_running_at = {k.key: now for k in mine}
            my_lost_since = {k.key: old.lost_since.get(k.key) or old.lost_at for k in my_lost}
            self._save_running(now, mine, my_running_at, my_lost, my_lost_since)

    def _restartable(self, session: Session) -> bool:
        return self.restart is not None and isinstance(self.restart(session), tuple)

    def reopen_lost(self) -> None:
        """`u`: start each session a restart ended again, in a tmux window of its own."""
        lost, tmux = self._lost(), self.tmux
        if not lost:
            self.say("no sessions to reopen")
            return
        if tmux is None or self.reopen is None:
            self.say(f"reopening sessions {self.no_tmux}")
            return
        near = tmux.own.id if tmux.own else ""
        remaining = []
        for kept in lost:
            found = self.reopen(kept)
            line = shell_line(found[0]) if found else None
            if found is None or line is None or not Path(kept.cwd).is_dir():
                remaining.append(kept)
                continue
            if not tmux.start_hidden(Start(line, kept.cwd, found[1]), near=near):
                remaining.append(kept)
        my_running = tuple(k for k in self.saved.running if self._in_scope(k.agent))
        my_running_at = {
            k.key: self.saved.running_at.get(k.key) or self.saved.saved_at for k in my_running
        }
        my_lost = tuple(remaining)
        my_lost_since = {
            k.key: self.saved.lost_since.get(k.key) or self.saved.lost_at for k in my_lost
        }
        self._save_running(self.saved.saved_at, my_running, my_running_at, my_lost, my_lost_since)
        opened = len(lost) - len(remaining)
        missed = f"; couldn't reopen {len(remaining)}" if remaining else ""
        self.say(f"reopened {opened} session{'s' if opened != 1 else ''}{missed}")

    def save_marks(self) -> None:
        """Keep the done marks for the next run, when they change."""
        marks = frozenset(self.done)
        if self.marks is None or marks == self._saved_marks:
            return
        self._saved_marks = marks
        with contextlib.suppress(OSError), lock_file(self.marks):
            other = (
                {k for k in load_marks(self.marks) if not self._in_scope(k.partition(":")[0])}
                if self.only_agents is not None
                else set()
            )
            write_json_atomic(self.marks, {"done": sorted(marks | other)})

    def beside(self) -> str | None:
        """The session whose pane caseback put beside itself, if any."""
        tmux = self.tmux
        if tmux is None or tmux.staged is None:
            return None
        return next((k for k, pane in tmux.panes.items() if pane.id == tmux.staged), None)

    # ── closing ─────────────────────────────────────────────────────────────
    def _session(self, key: str) -> Session | None:
        return next((s for s in self.sessions if s.key == key), None)

    def _ask(self, key: str, action: str) -> None:
        """Ask before closing or restarting a session, unless it can't be done."""
        session = self._session(key)
        if self.close is None or (action == "restart" and self.restart is None):
            self.say(f"{'closing' if action == 'close' else 'restarting'} sessions is off here")
        elif session is None or not session.alive:
            self.say("that session has already ended")
        elif key in self.closing or key in self.restarting:
            doing = "closing" if key in self.closing else "restarting"
            self.say(f"already {doing} {clean(session.label)}")
        elif sum(s.key == key and s.alive for s in self.sessions) > 1:
            self.say(f"two sessions share that conversation: {action} one from its own window")
        elif action == "restart" and (why_not := self._cant_restart(session)):
            self.say(f"can't restart {clean(session.label)}: {why_not}")
        else:
            self.confirming, self.action, self._question_shown = key, action, False
            self._asked = (session.pid, session.started_at)

    def idle_to_close(self) -> list[Session]:
        """Sessions D would close: idle, seen (not marked done), and not on screen beside
        caseback, nor already closing."""
        beside = self.beside()
        return [
            s for s in self.sessions
            if s.alive and s.status is Status.IDLE and s.pid and s.key not in self.done
            and s.key != beside and s.key not in self.closing and s.key not in self.restarting
            and sum(o.key == s.key and o.alive for o in self.sessions) == 1
        ]  # fmt: skip

    def _ask_close_idle(self) -> None:
        """D: ask before closing every idle session you've seen, saying how much memory
        that frees."""
        if self.close is None:
            self.say("closing sessions is off here")
            return
        idle = self.idle_to_close()
        if not idle:
            unseen = sum(1 for s in self.sessions if s.alive and s.key in self.done)
            self.say(
                "no idle sessions you've seen" + (": look at the done ones first" if unseen else "")
            )
            return
        self._idle = [(s.key, s.pid, s.started_at) for s in idle]
        self._idle_memory = sum(self.memory([s.pid for s in idle]).values())
        self.confirming, self.action, self._question_shown = CLOSE_IDLE, "close-idle", False

    def _close_idle_now(self) -> None:
        """Close what D asked about, skipping any that changed meanwhile."""
        assert self.close is not None
        self.refresh(max(time.time(), self.snapshot.taken_at))
        closed, kept = 0, 0
        for key, pid, started in self._idle:
            s = self._session(key)
            if (
                s is None
                or not s.alive
                or (s.pid, s.started_at) != (pid, started)
                or s.status is not Status.IDLE
                or s.key in self.done
                or sum(o.key == key and o.alive for o in self.sessions) != 1
            ):
                kept += 1
                continue
            if self.close(s):
                kept += 1
                continue
            self.closing[key] = (clean(s.label), time.time() + CLOSE_WAIT_SECONDS)
            closed += 1
        changed = f"; kept {kept} that changed meanwhile or couldn't be closed" if kept else ""
        self.say(f"closing {closed} idle session{'s' if closed != 1 else ''}…{changed}")

    def _cant_restart(self, session: Session) -> str:
        """Why `session` can't be restarted now, or "" if it can."""
        a = session.activity
        # watching is allowed (some sessions always are), with a warning in the question
        if session.status is Status.BUSY or (a is not None and a.agents_running):
            return "it's working; restart it once it's done"
        if self.tmux is None or session.key not in self.tmux.panes:
            return "it isn't in a tmux pane; close it with X, then pick it up with r"
        start = self._restart_start(session)
        return start if isinstance(start, str) else ""

    def _restart_start(self, session: Session) -> Start | str:
        """What starts `session` again in its pane, or why nothing can."""
        found = self.restart(session) if self.restart else None
        if isinstance(found, str):
            return clean(found)
        if not found or not found[0]:
            return f"caseback can't restart {clean(session.agent_name)} sessions"
        command, env = found
        line = shell_line(command)
        if line is None:
            return f"can't find {command[0]} on your PATH"
        if not Path(session.cwd).is_dir():
            return "its folder has gone"
        return Start(line, session.cwd, env)

    def cancel_question(self, why: str = "") -> None:
        if self.confirming is not None:
            self.confirming = None
            if why:
                self.say(why)

    def close_question(self) -> str:
        if self.action == "close-idle":
            n = len(self._idle)
            names = ", ".join(clean(s.label) for k, _, _ in self._idle if (s := self._session(k)))
            freed = f", using {size(self._idle_memory)}" if self._idle_memory else ""
            pronoun = "them" if n != 1 else "it"
            # the names last: on a narrow screen they give way, not the question
            return (
                f"Close {n} idle session{'s' if n != 1 else ''}{freed}?"
                f"  y closes {pronoun} (r brings {pronoun} back), any other key"
                f" keeps {pronoun}:  {names}"
            )
        session = self._session(self.confirming or "")
        if session is None:
            return ""
        label = clean(session.label)
        if self.action == "restart":
            update = clean(session.update)
            on = {"": "", "newer": " on the newer version"}.get(update, f" on {update}")
            lost = {
                Status.WAITING: " It is waiting for you: what it asked goes.",
                Status.WATCHING: " It is watching: what it left running stops, and won't"
                " start again unless you ask it to.",
            }.get(session.status, "")
            return (
                f"Restart {label}{on}?{lost}"
                "  y restarts it in the same conversation, any other key keeps it"
            )
        warning = {
            Status.BUSY: " It is working.",
            Status.WATCHING: " It is watching.",
            Status.WAITING: " It is waiting for you.",
        }
        return (
            f"Close {label}?{warning.get(session.status, '')}"
            "  y closes it (r brings it back), any other key keeps it"
        )

    def _answer(self, key: str) -> None:
        if not self._question_shown:
            return  # typed ahead or pasted with the X: not an answer to a question unseen
        asked, self.confirming = self.confirming, None
        if asked == CLOSE_IDLE:
            if key == "y" and self.close is not None:
                self._close_idle_now()
            else:
                self.say("kept them" if len(self._idle) != 1 else "kept it")
            return
        session = self._session(asked or "")
        if key != "y" or session is None or self.close is None:
            self.say("kept it")
            return
        same = [s for s in self.sessions if s.key == asked and s.alive]
        if len(same) != 1 or (session.pid, session.started_at) != self._asked:
            again = "X" if self.action == "close" else "R"
            self.say(f"that session changed meanwhile: kept it; press {again} again")
            return
        label = clean(session.label)
        if self.action == "restart":
            self._restart_now(session, label)
            return
        why_not = self.close(session)
        if why_not:
            self.say(f"didn't close {label}: {why_not}")
            return
        self.closing[session.key] = (label, time.time() + CLOSE_WAIT_SECONDS)
        self.say(f"closing {label}…")

    def _restart_now(self, session: Session, label: str) -> None:
        """Close the session, keeping its pane open so it can start again there.

        Everything needed to start it again is worked out first: if something is
        missing, the session is left running.
        """
        assert self.close is not None
        tmux = self.tmux
        cant = self._cant_restart(session)
        start = self._restart_start(session)
        pane = tmux.panes.get(session.key) if tmux else None
        if cant or not isinstance(start, Start) or tmux is None or pane is None:
            self.say(f"didn't restart {label}: {cant or 'it changed meanwhile'}")
            return
        tmux.keep_open(pane.id, keep=True)
        why_not = self.close(session)
        if why_not:
            tmux.keep_open(pane.id, keep=False)
            self.say(f"didn't restart {label}: {why_not}")
            return
        slow = time.time() + CLOSE_WAIT_SECONDS
        self.restarting[session.key] = Restarting(label, session.pid, pane.id, start, slow)
        self.say(f"restarting {label}…")

    def _check_closing(self) -> None:
        """Say how each close went: the card goes once its process has."""
        now = time.time()
        alive = {s.key for s in self.sessions if s.alive}
        running = {(s.key, s.pid) for s in self.sessions if s.alive}
        for key, r in list(self.restarting.items()):
            # not just unlisted: an agent can drop its record before its process has gone
            if (key, r.pid) not in running and not self.pid_alive(r.pid):
                del self.restarting[key]
                self._start_again(r)
            elif r.slow and now >= r.slow:
                self.restarting[key] = replace(r, slow=0.0)
                self.say(f"{r.label} is taking a while to close: it restarts once it has")
        for key, (label, give_up) in list(self.closing.items()):
            if key not in alive:
                del self.closing[key]
                self.say(f"closed {label}")
            elif now >= give_up:
                del self.closing[key]
                self.say(f"{label} is still running: close it from its own window")

    def _start_again(self, r: Restarting) -> None:
        """The restarted session has ended: start it again, in its pane if it can."""
        tmux = self.tmux
        if tmux is None:
            return
        if tmux.restart_in(r.pane, r.start):
            tmux.keep_open(r.pane, keep=False)
            self.say(f"restarted {r.label}")
            return
        tmux.keep_open(r.pane, keep=False)
        if tmux.start_hidden(r.start, near=r.pane):
            self.say(f"restarted {r.label} in a new tmux window")
        else:
            self.say(f"couldn't start {r.label} again: pick it up with r")

    def let_go(self) -> None:
        """caseback is quitting: panes kept open for a restart close as usual again."""
        if self.tmux:
            for r in self.restarting.values():
                self.tmux.keep_open(r.pane, keep=False)
        self.restarting.clear()

    def look_at(self, key: str | None) -> None:
        """The user has seen this session, so it is no longer waiting to be looked at."""
        self.done.discard(key or "")
        self.save_marks()

    # ── input ───────────────────────────────────────────────────────────────
    def handle_keys(self, keys: Sequence[str], frame: Frame, page: int) -> bool:
        """Apply one `read_keys()` burst safely. Returns False to quit."""
        # raw multi-line paste (terminal without bracketed paste) into an open AskBox:
        # keep newlines as spaces instead of submitting and leaking the rest as shortcuts
        if (
            self.ask_box is not None
            and not self._pasting
            and "paste_start" not in keys
            and len(keys) > 1
            and any(k in ("\n", "\r") for k in keys)
            and any(len(k) == 1 and k.isprintable() for k in keys)
        ):
            self._append_pasted(keys)
            return True
        for k in keys:
            had_overlay = (
                self.ask_box is not None
                or self.picker is not None
                or self.filtering
                or self.approval is not None
            )
            if not self.handle(k, frame, page):
                return False
            has_overlay = (
                self.ask_box is not None
                or self.picker is not None
                or self.filtering
                or self.approval is not None
            )
            if had_overlay and not has_overlay and not self._pasting:
                break  # drop leftover burst chars so they can't trigger dashboard keys like q
        return True

    def _append_pasted(self, keys: Sequence[str]) -> None:
        self._dirty = True
        for k in keys:
            self._handle_pasted_key(k)

    def _handle_pasted_key(self, key: str) -> None:
        char = (
            " "
            if key in ("\r", "\n", "\t")
            else (key if len(key) == 1 and key.isprintable() else "")
        )
        if not char:
            return
        if self.ask_box is not None:
            if not (char == " " and self.ask_box.prompt.endswith(" ")):
                self.ask_box.prompt += char
        elif self.filtering:
            self.filter_text += char
        elif self.picker is not None:
            self.picker.typed, self.picker.index, self.picker.top = self.picker.typed + char, 0, 0

    def _handle_paste(self, key: str) -> bool:
        if key == "paste_start":
            self._pasting = True
            return True
        if key == "paste_end" or (key == "\x1b" and self._pasting):
            # Esc too: should the end of a paste ever go missing, Esc gets the keys back
            self._pasting = False
            return True
        if self._pasting:
            self._handle_pasted_key(key)
            return True
        return False

    def handle(self, key: str, frame: Frame, page: int) -> bool:
        """Apply one key press. Returns False to quit."""
        self._dirty = True
        if self._handle_paste(key):
            return True
        if key == "\x0c":  # Ctrl-L: repaint after external terminal output
            self._screen_lines = []
            return True
        if key in ("focus", "blur"):  # not keys: whatever is open, coming back counts
            self.cancel_question()  # you looked away: a question left open isn't answered
            self.blurred = key == "blur"
            if key == "focus" and self.away:
                self.back()  # came back by tmux's own keys or the mouse
            elif key == "focus":
                self.tell_news()
            return True
        self.hold_until = time.time() + HOLD_SECONDS
        if self._handle_overlay(key, page):
            return True
        if key in ("q", "Q", "\x03"):
            return False
        if not self._handle_global(key) and frame.order:
            self._handle_session(key, frame, page)
        return True

    def _handle_overlay(self, key: str, page: int) -> bool:
        """A key for whatever is open over the cards; False if nothing is."""
        if self.confirming is not None:  # first: any key answers it
            self._answer(key)
        elif self.approval is not None:
            self._handle_approval(key, page)
        elif self.show_help:
            if key in ("?", "\x1b", "q", "Q", "\n", "\r", " ", "\x03"):
                self.show_help = False
        elif self.board_folder:
            if key in ("B", "q", "Q", "\x03", "\x1b"):
                self.board_folder = ""
                self.board_rows = []
            elif key == "r":
                self._read_board(self.board_folder)
            elif key == "A":
                self.open_approval()
            else:
                steps = {"up": -1, "down": 1, "j": 1, "k": -1, "pgdn": page, "pgup": -page}
                self.board_scroll = max(0, self.board_scroll + steps.get(key, 0))
        elif self.usage is not None:
            if key in ("U", "q", "Q", "\x03", "\x1b"):
                self.usage = None
            elif key in ("r", "\t") and self.usage_report:
                days = self.usage.days if key == "r" else (7 if self.usage.days == 30 else 30)
                self.usage = self.usage_report(time.time(), days)
                self.usage_scroll = 0
            else:
                step = {"up": -1, "down": 1, "j": 1, "k": -1, "pgdn": page, "pgup": -page}.get(
                    key, 0
                )
                self.usage_scroll = max(0, self.usage_scroll + step)
        elif self.messages.history is not None:
            self.messages.navigate(key, page)
        elif self.filtering:
            self._handle_filter(key)
        elif self.ask_box is not None:
            self._handle_ask(key)
        elif self.picker is not None:
            self.pick(key, page)
        else:
            return False
        return True

    def _handle_global(self, key: str) -> bool:
        """Keys that act regardless of which session is selected."""
        if key == "?":
            self.show_help = True
        elif key == "c":
            self.compact = not self.compact
            self.say("compact cards" if self.compact else "full cards")
        elif key == "/":
            self.filtering = True
        elif key in ("n", "r"):
            self.open_picker(key)
        elif key == "U":
            self.usage = (
                self.usage_report(time.time(), 30)
                if self.usage_report
                else usage.Report(30, error=usage.DISABLED)
            )
            self.usage_scroll = 0
        elif key == "M":
            if self.launcher is None:
                self.say("message history is unavailable here")
            else:
                self.messages.open_history()
        elif key == "m":
            self.open_message()
        elif key == "a":
            self.open_ask()
        elif key == "B":
            team_id = self.tmux.teams.get(self.selected or "", "") if self.tmux else ""
            team = teams.load_team(team_id)
            if team and self.routing_config.teams.enabled:
                self.board_scroll = 0
                self._read_board(team.project_cwd)
            else:
                self.say("select a Caseback team to see its task board")
        elif key == "A":
            self.open_approval()
        elif key == "u":
            self.reopen_lost()
        elif key == "\x1b" and self.filter_text and self.selected not in self.expanded:
            self.filter_text = ""
            self.say("filter cleared")
        else:
            return False
        return True

    def _handle_session(self, key: str, frame: Frame, page: int) -> None:
        order = frame.order
        idx = order.index(self.selected) if self.selected in order else 0
        before = self.selected
        if key in ("j", "down", "l", "right"):
            self.selected = order[min(idx + 1, len(order) - 1)]
        elif key in ("k", "up", "h", "left"):
            self.selected = order[max(idx - 1, 0)]
        elif key in ("g", "home"):
            self.selected, self.scroll = order[0], 0
        elif key in ("G", "end"):
            self.selected = order[-1]
        elif key == "pgdn":
            self._page(frame, page, down=True)
        elif key == "pgup":
            self._page(frame, page, down=False)
        elif key in ("\n", "\r") and self.selected:
            self.look_at(self.selected)
            if self.tmux and self.selected in self.tmux.panes:
                self.jump_to = self.selected
            else:
                self.expanded ^= {self.selected}
                if self.tmux and self.tmux.running:
                    self.say("that session isn't in a tmux pane, so here are its details")
                elif self.tmux is None and not self.told_no_tmux:
                    self.say(f"jumping into a session {self.no_tmux}, so here are its details")
                    self.told_no_tmux = True
        elif key == " " and self.selected:
            self.expanded ^= {self.selected}
            self.look_at(self.selected)
        elif key == "\x1b" and self.selected:
            if self.selected in self.expanded:
                self.expanded.discard(self.selected)
            elif self.filter_text:
                self.filter_text = ""
                self.say("filter cleared")
        elif key == "o" and self.selected:
            self.look_at(self.selected)
            session = next((s for s in self.sessions if s.key == self.selected), None)
            if session and open_folder(session.cwd):
                self.say(f"opened {short_home(session.cwd, str(Path.home()))}")
            else:
                self.say("can't open that folder here")
        elif key == "X" and self.selected:
            self._ask(self.selected, "close")
        elif key == "D":
            self._ask_close_idle()
        elif key == "R" and self.selected:
            self._ask(self.selected, "restart")
        elif key == "H" and self.selected:
            self.open_handoff(self.selected)
        elif key == "x":
            n, self.done = len(self.done), set()
            self.save_marks()
            self.say(f"cleared {n} done" if n else "nothing marked done")
        elif key == "\t":
            self._next_needing(order, idx)
        if self.selected != before:
            self.look_at(self.selected)  # only a key press counts as looking

    def _next_needing(self, order: list[str], idx: int) -> None:
        """Select the next session that needs you (waiting, or done and unseen), in
        the list's order, going round."""
        status = {s.key: s.status for s in self.sessions}
        needing = [
            k for k in order[idx + 1 :] + order[: idx + 1]
            if status.get(k) is Status.WAITING or k in self.done
        ]  # fmt: skip
        if not needing or needing == [self.selected]:
            self.say("no other session needs you" if needing else "no session needs you")
            return
        self.selected = needing[0]

    def _page(self, frame: Frame, page: int, *, down: bool) -> None:
        """Advance selection and scroll together so `draw()` keeps the paged position."""
        order = frame.order
        if not order:
            return
        if down:
            target = self.scroll + page
            self.selected = next(
                (k for k in order if frame.spans[k][0] >= target),
                order[-1],
            )
            self.scroll = max(target, frame.spans[self.selected][0])
        else:
            target = max(self.scroll - page, 0)
            self.selected = next(
                (k for k in reversed(order) if frame.spans[k][0] <= target),
                order[0],
            )
            self.scroll = min(target, frame.spans[self.selected][0])

    def _handle_filter(self, key: str) -> None:
        if key in ("\n", "\r"):
            self.filtering = False
        elif key in ("\x1b", "\x03"):
            self.filtering = False
            self.filter_text = ""
        elif key in ("\x7f", "\x08"):
            self.filter_text = self.filter_text[:-1]
        elif key == "\x15":  # Ctrl-U
            self.filter_text = ""
        elif key == "\x17":  # Ctrl-W
            self.filter_text = _trim_word(self.filter_text)
        elif len(key) == 1 and key.isprintable():
            self.filter_text += key

    def open_message(self) -> None:
        target = self._session(self.selected or "")
        if self.tmux is None:
            self.say(f"messaging {self.no_tmux}")
        elif not self.routing_config.send_enabled:
            self.say("messaging off · set [send] enabled = true in config.toml")
        elif not target or not target.alive:
            self.say("select a running session to message")
        else:
            self.ask_box = AskBox("Message", target.cwd, (), recipient=target)

    def _message_snapshot(self, now: float) -> Snapshot:
        with self._load_lock:
            return self._load(now)

    def _submit_message(self, target: Session, body: str) -> None:
        if not body.strip():
            self.say("type a message first")
        elif prompt_too_large(body):
            self.say("that message is too large")
        elif self.tmux:
            problem = self.messages.readiness(self.snapshot, target, self.tmux)
            if problem:
                self.say(problem)
                return
            self.ask_box = None
            self.say(f"Sending to {clean(target.label)}…")
            self.messages.submit(target, body, self._message_snapshot)

    def open_ask(self) -> None:
        """`a`: type a prompt and let caseback route to the best provider/model."""
        if self.tmux is None or self.launcher is None:
            self.say(f"starting a session {self.no_tmux}")
            return
        selected = self._session(self.selected or "")
        cwd = (
            selected.cwd
            if selected is not None and selected.cwd and Path(selected.cwd).is_dir()
            else self.launcher.here
        )
        where = short_home(cwd, self.launcher.home)
        self.ask_box = AskBox(
            title=f"Ask in {where}",
            cwd=cwd,
            roles=self.routing_config.role_names(),
        )

    def open_handoff(self, key: str) -> None:
        """`H`: ask a different provider for a second opinion on the selected session."""
        if self.tmux is None or self.launcher is None:
            self.say(f"starting a session {self.no_tmux}")
            return
        session = self._session(key)
        if session is None or not session.cwd or not Path(session.cwd).is_dir():
            self.say("that session's folder isn't available")
            return
        roles = self.routing_config.role_names()
        review_idx = roles.index("review") if "review" in roles else 0
        # read now: its card's details may never have been open, or not for a while
        changes = self.git.fresh(session.cwd, time.time()) if self.git is not None else None
        self.ask_box = AskBox(
            title=f"Second opinion on {clean(session.label)}",
            cwd=session.cwd,
            roles=roles,
            role_index=review_idx,
            prompt=_handoff_brief(session, changes),
            exclude_agents=frozenset({session.agent}),
            parent=session.key,
        )

    def _suggestion(
        self, box: AskBox, options: list[route.RouteCandidate]
    ) -> tuple[str, str] | None:
        if self.observer and options:
            if not box.project:
                box.project = learning.project_id(box.cwd)
            pair = self.observer.history.suggestion(box.project, box.role)
            if (
                pair
                and (pair[0] != options[0].agent or (pair[1] and pair[1] != options[0].model))
                and any(c.agent == pair[0] for c in options)
            ):
                return pair
        return None

    def _route_for(
        self, box: AskBox, *, prompt: str | None = None, cwd: str = ""
    ) -> route.RouteDecision:
        agents = self.launcher.agents if self.launcher is not None else ()
        return route.route(
            agents,
            self.snapshot,
            cwd=cwd or box.cwd,
            role=box.role,
            config=self.routing_config,
            strategy=box.strategy,
            source=box.cwd,
            prefer_agent=box.suggested[0] if box.suggested else "",
            prefer_model=box.suggested[1] if box.suggested else "",
            history=self.observer.history if self.observer else None,
            exclude_agents=box.exclude_agents,
            prompt="x" if prompt is None else prompt,  # preview filters to prompt-capable agents
            now=time.time(),
        )

    def _submit_ask(self, box: AskBox, reason: str, options: list[route.RouteCandidate]) -> None:
        """Start the chosen provider with the real prompt, optional in Auto."""
        if box.back is None and not box.prompt.strip():
            self.say("type a prompt first")
            return
        if prompt_too_large(clean_prompt(box.prompt)):
            self.say(f"that prompt is too large (limit {MAX_PROMPT_BYTES // 1024} KB)")
            return
        index = box.choice_index(options)
        if not options or index < 0:
            self.say(reason if not options else "your pick is unavailable, use ↑↓ to choose again")
            return
        picked = options[index]
        if box.preview and box.preview != (picked.agent, picked.model):
            self.say("the recommendation changed, check the selection and press Enter again")
            return
        try:
            tree = worktrees.plan(box.cwd) if box.worktree else None
        except worktrees.WorktreeError as exc:
            self.say(f"cannot plan worktree: {exc}")
            return
        cwd = str(tree.cwd) if tree else box.cwd
        team_id = ""
        team_spec: TeamLaunchSpec | None = None
        launch_prompt = box.prompt
        if box.team_mode:
            team_id = teams.new_team_id()
            agents = self.launcher.agents if self.launcher is not None else ()
            preview_dec = self._route_for(box, prompt=box.prompt or "x", cwd=cwd)
            launch_prompt = teams.lead_brief(
                team_id=team_id,
                lead_agent=picked.agent,
                project_cwd=box.cwd,
                strategy=preview_dec.strategy,
                read_only=preview_dec.read_only,
                cfg=self.routing_config,
                agents=agents,
                snap=self.snapshot,
                task=box.prompt,
                now=time.time(),
            )
        ready = self._route_for(box, prompt=launch_prompt, cwd=cwd)
        all_ready = ([ready.selected] if ready.selected else []) + list(ready.alternatives)
        chosen = next(
            (c for c in all_ready if c.agent == picked.agent and c.model == picked.model), None
        )
        if chosen is None:  # `picked` was routed with a stand-in prompt: never start that
            self.say(f"{picked.label} can't take that prompt now: pick again")
            return
        if box.team_mode and team_id:
            team_spec = TeamLaunchSpec(
                team_id=team_id,
                project_cwd=box.cwd,
                strategy=ready.strategy,
                agent=chosen.agent,
                model=chosen.model,
                effort=chosen.effort,
                read_only=ready.read_only,
                cwd=cwd,
            )
        self.ask_box = None
        self.start_with = Choice(
            label=chosen.label,
            detail=chosen.reason,
            cwd=cwd,
            worktree=tree,
            command=chosen.command,
            env=chosen.env,
            agent=chosen.agent,
            launch=learning.Launch(
                learning.project_id(box.cwd),
                "lead" if team_spec else box.role,
                chosen.agent,
                chosen.model,
                chosen.effort,
                "override" if index or box.suggested else "auto",
                team=team_id,
            )
            if self.observer
            else None,
            parent="" if team_spec else box.parent,
            role="lead" if team_spec else box.role,
            team=team_id,
            team_lead=team_spec,
        )

    def _handle_ask_controls(self, box: AskBox, key: str) -> bool:
        if key == "\x05" and not box.parent:  # Ctrl-E: Team mode in Auto or a, never in H/m
            if not self.routing_config.teams.enabled:
                self.say("teams off · set [teams] enabled = true in config.toml")
            else:
                box.team_mode = not box.team_mode
            return True
        if key == "\x07" and not box.parent:  # Ctrl-G in a, never in H
            box.worktree = not box.worktree
            return True
        if key == "\x14":  # Ctrl-T
            modes = config.STRATEGIES
            current = self._route_for(box).strategy
            box.strategy = modes[(modes.index(current) + 1) % len(modes)]
            box.suggested = box.override = box.preview = None
            return True
        if key == "\t":
            box.suggested = None
            box.role_index = (box.role_index + 1) % max(len(box.roles), 1)
            box.override = None
            box.preview = None
            return True
        return False

    def _handle_ask(self, key: str) -> None:
        box = self.ask_box
        if box is None:
            return
        if key in ("\x1b", "\x03"):
            self.picker = box.back if key == "\x1b" else None
            self.ask_box = None
            return
        if box.recipient:
            if key in ("\n", "\r"):
                self._submit_message(box.recipient, box.prompt)
            else:
                self._edit_prompt(box, key)
            return
        if self._handle_ask_controls(box, key):
            return
        decision = self._route_for(box)
        options = ([decision.selected] if decision.selected else []) + list(decision.alternatives)
        if key == "\x19":  # Ctrl-Y
            box.suggested = None if box.suggested else self._suggestion(box, options)
            box.override = box.preview = None
        elif key in ("down", "\x0e", "up", "\x10"):
            if options:
                step = 1 if key in ("down", "\x0e") else -1
                idx = box.choice_index(options)
                picked = options[(idx + step) % len(options) if idx >= 0 else 0]
                box.override = box.preview = (picked.agent, picked.model)
        elif key in ("\n", "\r"):
            self._submit_ask(box, decision.reason, options)
        else:
            self._edit_prompt(box, key)

    @staticmethod
    def _edit_prompt(box: AskBox, key: str) -> None:
        if key in ("\x7f", "\x08"):
            box.prompt = box.prompt[:-1]
        elif key == "\x15":
            box.prompt = ""
        elif key == "\x17":
            box.prompt = _trim_word(box.prompt)
        elif len(key) == 1 and key.isprintable():
            box.prompt += key

    def open_picker(self, key: str) -> None:
        if self.launcher is None or self.tmux is None:
            self.say(f"starting a session {self.no_tmux}")
            return
        if key == "n":  # opens on the folders in the one caseback started in
            launcher = self.launcher
            self.picker = Picker(
                "Start a new session in",
                launcher.new(),
                typed=launcher.folder_path(launcher.here) if Path(launcher.here).is_dir() else "",
                browse=launcher.browse,
                then=self._start_options,
            )
            return
        running = {s.key for s in self.sessions if s.alive}
        choices = self.launcher.resume(running)
        if choices:
            self.picker = Picker("Pick up a conversation", choices)
        else:
            self.say("no past conversations to pick up")

    def _start_options(self, folder: Choice) -> list[Choice]:
        assert self.launcher is not None
        project = self.routing_config.project(folder.cwd)
        manual = [c for c in self.launcher.agents_in(folder) if project.allows(c.agent)]
        available = {c.agent for c in manual}
        if any(
            a.id in available and getattr(a, "accepts_prompt", False) for a in self.launcher.agents
        ):
            auto = Choice(
                "Auto", "choose a provider and model by role and usage", folder.cwd, (), auto=True
            )
            return [auto, *manual]
        return manual

    def pick(self, key: str, page: int) -> None:
        """A key pressed while the picker is open."""
        picker = self.picker
        if picker is None:
            return
        shown = picker.shown
        if key == "\x1b":
            self.picker = picker.parent  # step back if on a sub-picker, else close
        elif key == "\x03":
            self.picker = None
        elif key in ("\n", "\r"):
            if not shown:
                return
            chosen = shown[min(picker.index, len(shown) - 1)]
            following = picker.then(chosen) if picker.then else []
            if (
                picker.then
                and not following
                and not self.routing_config.project(chosen.cwd).allows(chosen.agent)
            ):
                self.say("no available provider for this folder")
                return
            if len(following) > 1:  # several agents could start here: which one?
                home = self.launcher.home if self.launcher else str(Path.home())
                where = short_home(chosen.cwd, home)
                self.picker = Picker(f"Start in {where} with", following, parent=picker)
            else:
                self._ask_or_start((following or [chosen])[0], picker)
        elif key in ("down", "up", "pgdn", "pgup", "\x0e", "\x10"):
            step = {
                "down": 1, "\x0e": 1, "up": -1, "\x10": -1, "pgdn": page, "pgup": -page
            }[key]  # fmt: skip
            picker.index = max(0, min(picker.index + step, len(shown) - 1))
        elif (
            picker.browse is not None
            and self.launcher is not None
            and self._browse_key(picker, key, shown)
        ):
            return
        elif key in ("\x7f", "\x08"):
            picker.typed, picker.index, picker.top = picker.typed[:-1], 0, 0
        elif key == "\x15":  # Ctrl-U
            picker.typed, picker.index, picker.top = "", 0, 0
        elif key == "\x17":  # Ctrl-W
            picker.typed, picker.index, picker.top = _trim_word(picker.typed), 0, 0
        elif len(key) == 1 and key.isprintable():
            picker.typed, picker.index, picker.top = picker.typed + key, 0, 0

    def _ask_or_start(self, choice: Choice, picker: Picker) -> None:
        """Ask what's left to ask about a new session (its model, its name), then start it."""
        launcher = self.launcher
        if choice.auto and launcher:
            available = {c.agent for c in picker.choices if not c.auto}
            self.ask_box = AskBox(
                title=f"Auto in {short_home(choice.cwd, launcher.home)}",
                cwd=choice.cwd,
                roles=self.routing_config.role_names(),
                exclude_agents=frozenset(a.id for a in launcher.agents if a.id not in available),
                back=picker,
            )
            self.picker = None
            return
        question = launcher.question(choice) if launcher else None
        if question is not None:
            self.picker = Picker(
                question.title, [], parent=picker, load=question.options,
                typed_choice=question.typed, typed_first=question.typed_first,
            )  # fmt: skip
            return
        ready = launcher.ready(choice) if launcher else choice
        self.picker = None
        if ready is None:
            self.say("its agent couldn't start it as asked")
            return
        if ready.fresh and self.observer:
            ready = replace(
                ready,
                launch=learning.Launch(
                    learning.project_id(ready.cwd),
                    "default",
                    ready.agent,
                    ready.model or "",
                    "",
                    "manual",
                ),
            )
        self.start_with = ready

    def _browse_key(self, picker: Picker, key: str, shown: list[Choice]) -> bool:
        """Moving between folders in `n`: True if the key did."""
        launcher = self.launcher
        assert launcher is not None
        chosen = shown[min(picker.index, len(shown) - 1)] if shown else None
        if key in ("right", "\t") and chosen is not None:
            typed = launcher.folder_path(chosen.cwd)
            if typed == picker.typed:  # ./ : already in it
                return True
        elif key == "left" or (key in ("\x7f", "\x08") and picker.typed.endswith("/")):
            if not picker.browsing:
                return key == "left"
            typed = launcher.up(picker.typed)
        elif key == "\x12":  # Ctrl-R: your recent folders, or back to browsing
            typed = "" if picker.browsing else launcher.folder_path(launcher.here)
        else:
            return False
        picker.typed, picker.index, picker.top = typed, 0, 0
        return True

    # ── drawing ─────────────────────────────────────────────────────────────
    def _display_snapshot(self) -> Snapshot:
        if not self.filter_text:
            return self.snapshot
        matched = [s for s in self.snapshot.sessions if matches(s, self.filter_text)]
        return replace(self.snapshot, sessions=matched)

    def _changes(self, now: float) -> dict[str, gitdiff.Changes | None]:
        """The uncommitted changes in the folders of the sessions whose details are open."""
        if self.git is None:
            return {}
        folders = {s.cwd for s in self.sessions if s.key in self.expanded and s.cwd}
        return {f: self.git.get(f, now) for f in folders}

    def draw(self, tick: int) -> tuple[Frame, int]:
        cols, rows = shutil.get_terminal_size((120, 40))
        now = time.time()
        browsing = now < self.hold_until
        held: Sequence[str] = self.order if browsing else ()
        if self._pending_order and not browsing:
            ranked = [
                replace(s, status=prior[0], status_since=prior[1])
                if (prior := self._pending_order.get(s.key))
                else s
                for s in self.sessions
            ]
            held = [s.key for s in sort_sessions(ranked, self.done)]
        session_teams, team_groups = self._team_context()
        ctx = Context(
            now=now,
            width=cols - 1,
            home=str(Path.home()),
            painter=self.painter,
            tick=tick,
            context_window=self.context_window,
            selected=self.selected,
            expanded=self.expanded,
            done=frozenset(self.done),
            held=held,
            untracked=self.untracked(),
            compact=self.compact,
            animate=self.animate,
            filter_text=self.filter_text,
            order_held=bool(browsing and held and len(self.snapshot.sessions) > 1),
            changes=self._changes(now),
            links=self.tmux.links if self.tmux is not None else {},
            session_teams=session_teams,
            team_groups=team_groups,
        )
        frame = build(self._display_snapshot(), ctx, unfiltered=self.snapshot)
        self.order = frame.order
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
        if self.show_help:
            visible = self.help_lines(cols, view)
        elif self.approval is not None:
            visible = self.approval_lines(self.approval, cols, view)
        elif self.board_folder:
            visible = self.board_lines(cols, view)
        elif self.usage is not None:
            report = self.usage.lines(self.snapshot)
            if self.observer and self.observer.history.error:
                report.insert(1, self.observer.history.error)
            self.usage_scroll = min(self.usage_scroll, max(len(report) - view, 0))
            visible = [
                " "
                + self.painter.fit(
                    [
                        (
                            line,
                            t.bold(t.ACCENT)
                            if i == 0
                            else t.TEXT
                            if line.startswith(" ")
                            else t.bold(t.OK),
                        )
                    ],
                    cols - 2,
                )
                for i, line in enumerate(report)
                if self.usage_scroll <= i < self.usage_scroll + view
            ]
        elif self.messages.history is not None:
            visible = self.messages.history_lines(self.painter, cols, view)
        elif self.ask_box is not None:
            visible = self.ask_lines(self.ask_box, cols, view)
        elif self.picker is not None:
            visible = self.picker_lines(self.picker, cols, view)
        elif not frame.body and not self.snapshot.taken_at:  # the first load is under way
            visible = ["", " " + self.painter.fit([("Loading your sessions…", t.MUTED)], cols - 2)]
        elif not frame.body and self.filter_text:
            visible = [
                "",
                " "
                + self.painter.fit(
                    [
                        ("No sessions match ", t.MUTED),
                        (self.filter_text, t.bold(t.ACCENT)),
                        ("  (press Esc to clear)", t.MUTED),
                    ],
                    cols - 2,
                ),
            ]
        elif not frame.body and self.launcher is not None:
            visible = ["", " " + self.painter.fit([(
                "Press n to start a session, or r to pick up a past conversation.", t.TEXT
            )], cols - 2)]  # fmt: skip
        visible += [""] * (view - len(visible))

        lines = frame.header + visible + [self.footer(cols, len(frame.body), view, frame.order)]
        self._paint(lines, cols, rows)
        self._dirty = False
        return frame, view

    def _paint(self, lines: list[str], cols: int, rows: int) -> None:
        """A spinner tick should only repaint the rows that changed."""
        previous = self._screen_lines
        if self._screen_size != (cols, rows) or len(previous) != len(lines) or len(lines) > rows:
            update = "\x1b[H" + "\x1b[K\n".join(lines) + "\x1b[K\x1b[J"
        else:
            update = "".join(
                f"\x1b[{row};1H{line}\x1b[K"
                for row, (old, line) in enumerate(zip(previous, lines, strict=True), 1)
                if line != old
            )
        if update:
            sys.stdout.write(update)
            sys.stdout.flush()
        self._screen_size = (cols, rows)
        self._screen_lines = lines

    def untracked(self) -> set[str]:
        """Running sessions Enter can't jump to, when tmux is running to jump with."""
        tmux = self.tmux
        if tmux is None or not tmux.running:
            return set()
        return {s.key for s in self.sessions if s.alive and s.pid > 0 and s.key not in tmux.panes}

    def _sync_team_leads(self) -> None:
        """Bind a newly started Team Lead's permanent session key once its conversation appears."""
        if not self.tmux or not self.tmux.teams or self.close is None:
            return
        by_key = {s.key: s for s in self.sessions if s.alive}
        for session_key, team_id in self.tmux.teams.items():
            pane = self.tmux.panes.get(session_key)
            if pane is None:
                continue
            tags = self.tmux.pane_tags.get(pane.id)
            if tags is None or tags.parent or tags.role != "lead":
                continue
            session = by_key.get(session_key)
            if session is None or not teams.has_permanent_session_key(session):
                continue
            record = teams.load_team(team_id)
            if record is not None and not record.lead.session_key:
                teams.bind_lead_session(team_id, session, pane)

    def _refresh_approvals(self, now: float) -> None:
        if not self.routing_config.teams.enabled or self.close is None:
            self._pending_approvals = []
            self.approval = None
            return
        self._pending_approvals = teams.pending_approvals(now=now)
        if self.approval is not None:
            fresh = teams.load_approval(self.approval.team_id, self.approval.request_id)
            if fresh is None or fresh.status != "pending" or fresh.expires_at <= now:
                self.approval = self._pending_approvals[0] if self._pending_approvals else None
                self.approval_scroll = 0
                self._approval_shown = False

    def _register_team_lead(self, spec: TeamLaunchSpec, pane_id: str, tmux: Tmux) -> None:
        state = tmux.pane_state(pane_id)
        lead = teams.LeadRecord(
            server=tmux.server_id(),
            pane=pane_id,
            tty=state.tty if state else "",
            root_pid=state.pid if state else 0,
            started_at=time.time(),
            session_key="",
            agent=spec.agent,
            model=spec.model,
            effort=spec.effort,
            read_only=spec.read_only,
            cwd=spec.cwd or spec.project_cwd,
        )
        with contextlib.suppress(OSError):
            teams.create_team(
                project_cwd=spec.project_cwd,
                strategy=spec.strategy,
                lead=lead,
                team_id=spec.team_id,
            )

    def _team_context(self) -> tuple[dict[str, str], dict[str, TeamGroup]]:
        if self.tmux is None or not self.tmux.teams:
            return {}, {}
        session_teams = dict(self.tmux.teams)
        pending_counts: dict[str, int] = {}
        for req in self._pending_approvals:
            pending_counts[req.team_id] = pending_counts.get(req.team_id, 0) + 1
        groups: dict[str, TeamGroup] = {}
        now = time.time()
        max_agents = self.routing_config.teams.max_agents
        for team_id in set(session_teams.values()):
            record = teams.load_team(team_id)
            label = Path(record.project_cwd).name if record and record.project_cwd else team_id[:8]
            lead_key = record.lead.session_key if record else ""
            roles: dict[str, str] = {}
            done_keys: set[str] = set()
            slots_used = 0
            done_occupying = 0
            if record is not None:
                if lead_key:
                    roles[lead_key] = "lead"
                for m in record.members:
                    if m.session_key:
                        roles[m.session_key] = m.member_id
                        if m.status == "done":
                            done_keys.add(m.session_key)
                slots_used = teams.active_slots(record, self.snapshot, self.tmux, now=now)
                done_occupying = len(
                    teams.retirable_members(record, self.snapshot, self.tmux, now=now)
                )
            groups[team_id] = TeamGroup(
                team_id=team_id,
                label=label,
                lead_key=lead_key,
                pending_approvals=pending_counts.get(team_id, 0),
                roles=roles,
                slots_used=slots_used,
                max_agents=max_agents if record is not None else 0,
                done_occupying=done_occupying,
                done_keys=frozenset(done_keys),
            )
        return session_teams, groups

    def _read_board(self, folder: str) -> None:
        if self.tmux is None:
            return
        try:
            board = tasks.refresh(tasks.board_path(folder), self.snapshot, self.tmux)
        except (OSError, sqlite3.Error, tasks.BoardError) as exc:
            self.say(f"cannot read task board · {clean(exc)}")
            return
        self.board_folder = folder
        self.board_rows = list(board.values())

    def board_lines(self, cols: int, view: int) -> list[str]:
        rows = self.board_rows
        done = sum(row.state == "done" for row in rows)
        ready = sum(row.state == "ready" for row in rows)
        title = [
            ("TASKS  ", t.bold(t.ACCENT)),
            (clean(Path(self.board_folder).name), t.bold(t.TEXT)),
            (f"  ·  {done}/{len(rows)} done  ·  {ready} ready", t.MUTED),
        ]
        lines = [" " + self.painter.fit(title, cols - 2, flex=1)]
        if not rows:
            hint = "No tasks yet. From the Lead, use caseback team task add."
            return [*lines, " " + self.painter.fit([(hint, t.MUTED)], cols - 2)]
        count = max(view - 1, 1)
        self.board_scroll = min(self.board_scroll, max(len(rows) - count, 0))
        colors = {"done": t.OK, "running": t.ACCENT, "failed": t.WARN, "ready": t.TEXT}
        for row in rows[self.board_scroll : self.board_scroll + count]:
            context = row.role
            if row.blocked_by:
                context = "needs " + ", ".join(f"#{n}" for n in row.blocked_by)
            elif row.attempts:
                context = f"{row.attempts[-1].member_id} · try {len(row.attempts)}"
            segs = [
                (f"#{row.id:<3} ", t.MUTED),
                (f"{row.state:<10}", t.bold(colors.get(row.state, t.MUTED))),
                (f"{context:<22}  " if cols >= 70 else f"{context}  ", t.MUTED),
                (clean(row.prompt), t.TEXT),
            ]
            lines.append(" " + self.painter.fit(segs, cols - 2))
        return lines

    def open_approval(self) -> None:
        self._refresh_approvals(time.time())
        if not self._pending_approvals:
            self.say("no pending team approvals")
            return
        self.approval = self._pending_approvals[0]
        self.approval_scroll = 0
        self._approval_shown = False
        self._approval_prompt_visible = False

    def _handle_approval(self, key: str, page: int) -> None:
        req = self.approval
        if req is None:
            return
        if key in ("\x1b", "\x03", "q", "Q"):
            self.approval = None
            self._approval_shown = False
            self._approval_prompt_visible = False
            return
        step = {"up": -1, "down": 1, "k": -1, "j": 1, "pgup": -page, "pgdn": page}.get(key, 0)
        if step:
            self.approval_scroll = max(0, self.approval_scroll + step)
            return
        if key == "y" and self._approval_shown and not self._approval_prompt_visible:
            self.say("terminal too small to view prompt — resize taller to approve")
            return
        if (
            key in ("y", "n")
            and self._approval_shown
            and (key == "n" or self._approval_prompt_visible)
        ):
            decision = "approved" if key == "y" else "denied"
            decided, err = teams.decide_approval(
                req.team_id,
                req.request_id,
                decision=decision,
                consumer_id=self._consumer_id,
            )
            self._refresh_approvals(time.time())
            self.approval = self._pending_approvals[0] if self._pending_approvals else None
            self.approval_scroll = 0
            self._approval_shown = False
            self._approval_prompt_visible = False
            if decided is None:
                self.say(f"approval not recorded: {err}")
            else:
                self.say(f"{decision} {clean(req.member_id)} ({clean(req.agent_name)})")

    def approval_lines(self, req: teams.ApprovalRequest, cols: int, view: int) -> list[str]:
        p = self.painter
        perm = "read-only" if req.read_only else "write"
        model = f" · {clean(req.model)}" if req.model else ""
        effort = f" · {clean(req.effort)}" if req.effort else ""
        where = short_home(clean(req.worktree_path or req.cwd), str(Path.home()))
        full_head = [
            "",
            " "
            + p.fit(
                [
                    ("◆ Team delegation approval   ", t.bold(t.WARN)),
                    (f"team {req.team_id[:8]} · {clean(req.member_id)}", t.MUTED),
                ],
                cols - 2,
            ),
            "",
            " "
            + p.fit(
                [
                    ("Role         ", t.MUTED),
                    (clean(req.role), t.bold(t.TEXT)),
                    ("   ·   Permissions  ", t.MUTED),
                    (perm, t.bold(t.OK if req.read_only else t.WARN)),
                ],
                cols - 2,
            ),
            " "
            + p.fit(
                [
                    ("Provider     ", t.MUTED),
                    (clean(req.agent_name) + model + effort, t.bold(t.TEXT)),
                ],
                cols - 2,
            ),
            " " + p.fit([("Checkout     ", t.MUTED), (where, t.TEXT)], cols - 2),
        ]
        if req.branch:
            full_head.append(
                " " + p.fit([("Worktree     ", t.MUTED), (clean(req.branch), t.ACCENT)], cols - 2)
            )
        full_head += [
            " " + p.fit([("Reason       ", t.MUTED), (clean(req.reason), t.TEXT)], cols - 2),
            "",
            " " + p.fit([("Prompt (↑↓ / PgUp / PgDn to scroll):", t.bold(t.TEXT))], cols - 2),
        ]
        if view > len(full_head):
            head = full_head
        else:
            branch_note = f" ({clean(req.branch)})" if req.branch else ""
            head = [
                " "
                + p.fit(
                    [
                        ("◆ Approve ", t.bold(t.WARN)),
                        (f"{clean(req.member_id)} · {clean(req.role)} · ", t.TEXT),
                        (perm, t.bold(t.OK if req.read_only else t.WARN)),
                        (f" · {clean(req.agent_name)}{model}", t.MUTED),
                    ],
                    cols - 2,
                ),
                " " + p.fit([("Checkout  ", t.MUTED), (where + branch_note, t.TEXT)], cols - 2),
                " " + p.fit([("Prompt (↑↓ scroll):", t.bold(t.TEXT))], cols - 2),
            ]
        wrap_w = max(cols - 6, 20)
        prompt_rows: list[str] = []
        for raw_line in (req.prompt or "(empty prompt)").splitlines() or [""]:
            wrapped = textwrap.wrap(clean(raw_line), width=wrap_w) or [""]
            prompt_rows.extend(wrapped)
        room = view - len(head)
        if room < 1:
            self._approval_shown = True
            self._approval_prompt_visible = False
            warn = " " + p.fit(
                [("Terminal too small to show prompt — resize taller to approve", t.bold(t.WARN))],
                cols - 2,
            )
            return [*head[: max(view - 1, 0)], warn][:view]
        self.approval_scroll = max(0, min(self.approval_scroll, max(len(prompt_rows) - room, 0)))
        shown_prompt = [
            "   " + p.fit([(line, t.TEXT)], cols - 4)
            for line in prompt_rows[self.approval_scroll : self.approval_scroll + room]
        ]
        self._approval_shown = True
        self._approval_prompt_visible = bool(shown_prompt)
        return (head + shown_prompt)[:view]

    def help_lines(self, cols: int, view: int) -> list[str]:
        p = self.painter
        title = [
            ("Keyboard shortcuts", t.bold(t.TEXT)),
            ("  (press ? or Esc to close)", t.MUTED),
        ]
        lines = ["", " " + p.fit(title, cols - 2), ""]
        key_width = max(len(k) for k, _ in HELP_ROWS) + 2
        for key_label, desc in HELP_ROWS:
            segs = [("  " + key_label.ljust(key_width), t.bold(t.ACCENT)), (desc, t.TEXT)]
            lines.append(" " + p.fit(segs, cols - 2))
        return lines[:view]

    def ask_lines(self, box: AskBox, cols: int, view: int) -> list[str]:
        p = self.painter
        if box.recipient and self.tmux:
            problem = self.messages.readiness(self.snapshot, box.recipient, self.tmux)
            return self.messages.compose_lines(
                box.recipient, box.prompt, problem, p, cols=cols, view=view
            )
        decision = self._route_for(box)
        options = ([decision.selected] if decision.selected else []) + list(decision.alternatives)
        idx = box.choice_index(options)
        box.preview = (options[idx].agent, options[idx].model) if options and idx >= 0 else None
        role_note = f"[{box.role} · {decision.strategy}" + (
            " · read-only]" if decision.read_only else "]"
        )
        title: list[Seg] = [(box.title, t.bold(t.TEXT)), ("  " + role_note, t.ACCENT)]
        prompt_line: list[Seg] = [
            ("❯ ", t.bold(t.ACCENT)),
            (box.prompt + "▏", t.TEXT),
        ]
        if box.back and not box.prompt:
            prompt_line.append((" Optional task · leave blank for an interactive session", t.MUTED))
        lines = [
            "",
            " " + p.fit(title, cols - 2, flex=0),
            "",
            " " + p.fit(prompt_line, cols - 2),
            "",
        ]
        if not box.parent:
            note = (
                "new worktree from HEAD · committed files only"
                if box.worktree
                else "current folder"
            )
            toggle = "Ctrl-G  use current folder" if box.worktree else "Ctrl-G  new Git worktree"
            team_seg: list[Seg] = []
            if box.team_mode:
                team_seg = [
                    ("   ·   ", t.MUTED),
                    (f"Team (up to {self.routing_config.teams.max_agents})", t.bold(t.ACCENT)),
                    ("   Ctrl-E single", t.MUTED),
                ]
            elif self.routing_config.teams.enabled:
                team_seg = [("   Ctrl-E  team", t.MUTED)]
            lines[2] = " " + p.fit(
                [(note, t.WARN if box.worktree else t.TEXT), ("   " + toggle, t.MUTED), *team_seg],
                cols - 2,
            )
        if options:
            reason = decision.reason
            if idx < 0:
                reason = "your pick is unavailable, use ↑↓ to choose again"
            elif box.override:
                reason = f"your pick · {options[idx].label}"
            lines.append(" " + p.fit([("route  ", t.MUTED), (reason, t.TEXT)], cols - 2))
            lines.append("")
            labels = [
                c.label + (" · default model" if box.back and not c.model else "") for c in options
            ]
            label_w = min(max(width(label) for label in labels), max(cols // 2, 20))
            for i, cand in enumerate(options):
                here = i == idx
                pad = " " * max(label_w - width(labels[i]), 0)
                lines.append(
                    " "
                    + p.fit(
                        [
                            (" › " if here else "   ", t.ACCENT),
                            (labels[i], t.bold(t.TEXT) if here else t.TEXT),
                            (pad + "   " + cand.reason, t.MUTED),
                        ],
                        cols - 2,
                    )
                )
        else:
            lines.append(" " + p.fit([("⚠ ", t.WARN), (decision.reason, t.WARN)], cols - 2))
        if box.suggested:
            lines.append(" " + p.fit([("Ctrl-Y  undo suggested choice", t.ACCENT)], cols - 2))
        elif pair := self._suggestion(box, options):
            provider = next(c.agent_name for c in options if c.agent == pair[0])
            label = f"{provider} ({pair[1]})" if pair[1] else provider
            lines.append(
                " "
                + p.fit(
                    [(f"Ctrl-Y  try {label} · your usual pick here for {box.role}", t.ACCENT)],
                    cols - 2,
                )
            )
        if box.team_mode and options and idx >= 0 and self.launcher is not None:
            lead_cand = options[idx]
            lines += ["", " " + p.fit([("Available teammates", t.bold(t.TEXT))], cols - 2)]
            peers = teams.available_teammates(
                lead_cand.agent,
                box.cwd,
                self.launcher.agents,
                self.snapshot,
                self.routing_config,
            )
            if not peers:
                lines.append(
                    " " + p.fit([("   none eligible for this project", t.MUTED)], cols - 2)
                )
            for peer in peers:
                detail = (
                    peer.blocked_reason
                    if peer.blocked_reason
                    else (
                        f"{peer.remaining_percent:.0f}% remaining"
                        if peer.remaining_percent is not None
                        else "available"
                    )
                )
                model_part = f" · {peer.model}" if peer.model else ""
                style = t.WARN if peer.blocked_reason else t.OK
                lines.append(
                    " "
                    + p.fit(
                        [
                            ("   " + peer.agent_name + model_part + "   ", t.TEXT),
                            (detail, style),
                        ],
                        cols - 2,
                    )
                )
        warm = None if box.worktree else decision.warm_session
        if warm is not None and warm.activity is not None:
            left = duration(max(warm.activity.cache_expires_at - time.time(), 0))
            lines += [
                "",
                " "
                + p.fit(
                    [
                        ("warm session here: ", t.MUTED),
                        (clean(warm.label), t.TEXT),
                        (f"  (cache warm {left})", t.OK),
                    ],
                    cols - 2,
                ),
            ]
        return lines[:view]

    def picker_lines(self, picker: Picker, cols: int, view: int) -> list[str]:
        p = self.painter
        title: list[Seg] = [(picker.title, t.bold(t.TEXT)), ("  " + picker.typed + "▏", t.ACCENT)]
        if picker.browse is not None and not picker.typed:
            title.append(("recent folders", t.MUTED))
        lines = ["", " " + p.fit(title, cols - 2), ""]
        shown = picker.shown
        # notes in a column, unless a long label would push them off the screen
        label_w = min(max((width(c.label) for c in shown), default=0), max(cols // 2, 20))
        room = max(view - len(lines), 1)
        if picker.index < picker.top:
            picker.top = picker.index
        elif picker.index >= picker.top + room:
            picker.top = picker.index - room + 1
        picker.top = max(0, min(picker.top, max(len(shown) - room, 0)))
        for i, choice in enumerate(shown[picker.top : picker.top + room], picker.top):
            here = i == picker.index
            pad = " " * max(label_w - width(choice.label), 0)
            lines.append(" " + p.fit([
                (" › " if here else "   ", t.ACCENT),
                (choice.label, t.bold(t.TEXT) if here else t.TEXT),
                (pad + "   " + choice.detail, t.MUTED),
            ], cols - 2))  # fmt: skip
        if not shown:
            lines.append(" " + p.fit([("   nothing matches", t.MUTED)], cols - 2))
        return lines[:view]

    def footer(self, cols: int, total: int, view: int, order: list[str] | None = None) -> str:
        p = self.painter
        where = ""
        if total > view:
            items = self.order if order is None else order
            if items:
                pos = items.index(self.selected) + 1 if self.selected in items else 1
                where = f"{pos}/{len(items)}"
            else:
                where = f"{self.scroll + 1}-{min(self.scroll + view, total)}/{total}"
        room = max(cols - 2 - (len(where) + 1 if where else 0), 0)
        flashing = self.flash and time.time() < self.flash_until
        if self.filtering:
            segs = [
                ("/ ", t.bold(t.ACCENT)),
                (self.filter_text + "▏", t.TEXT),
                ("   " + HELP_FILTER, t.MUTED),
            ]
            return " " + p.fit(segs, max(cols - 2, 0))
        if self.confirming is not None:
            question = [(self.close_question(), t.bold(t.WARN))]
            self._question_shown = True  # drawn now: the next key answers it
            return " " + p.fit(question, max(cols - 2, 0))
        if self.show_help:
            hint = [("press ? or Esc to return to sessions", t.MUTED)]
            return " " + p.fit(hint, max(cols - 2, 0))
        has_tmux = bool(self.launcher or (self.tmux and self.tmux.panes))
        wide_help = HELP_TMUX_WIDE if has_tmux else HELP_WIDE
        narrow_help = HELP_TMUX_NARROW if has_tmux else HELP_NARROW
        help_line = wide_help if len(wide_help) <= room else narrow_help
        panes = self.tmux.panes if self.tmux else {}
        updates = sum(
            1 for s in self.sessions
            if s.alive and s.update and s.key in panes and s.status is not Status.BUSY
        )  # fmt: skip
        if lost := self._lost():  # ended by a restart: offered before anything else
            n = len(lost)
            lost_line = f"↺ {n} session{'s' if n != 1 else ''} ended by a restart: u reopens"
            help_line = f"{lost_line}   {narrow_help}"
            help_line = help_line if len(help_line) <= room else lost_line
        elif updates:  # ones R could restart now, before the usual keys
            update_line = f"↑ {updates} can update (R)   {narrow_help}"
            help_line = update_line if len(update_line) <= room else help_line
        if (
            self.tmux
            and self.routing_config.send_enabled
            and not self.away
            and not updates
            and not lost
            and self.selected
            and (target := self._session(self.selected)) is not None
        ):
            problem = self.messages.readiness(self.snapshot, target, self.tmux)
            state = "unavailable" if problem else "ready"
            full_msg = f"m message {state}   M history   {narrow_help}"
            short_msg = f"m message {state}   M history   ? help  q quit"
            if len(full_msg) <= room:
                help_line = full_msg
            elif len(short_msg) <= room:
                help_line = short_msg
            else:
                help_line = f"m message {state}"
        if self.away and self.back_key and self.tmux and self.tmux.inside:
            help_line = f"you're in a session beside caseback: {self.back_key} comes back"
        if self.approval is not None:
            help_line, where = "y approve   n deny   ↑↓/PgUp/PgDn scroll prompt   Esc dismiss", ""
        elif self.ask_box is not None:
            help_line, where = HELP_ASK, ""
            if self.ask_box.recipient:
                help_line = "⏎ send   Ctrl-U clear   esc cancel"
            elif self.ask_box.back:
                help_line = HELP_ASK.replace("esc cancel", "esc back")
        elif self.usage is not None:
            help_line, where = "Tab 7/30 days   ↑↓ scroll   r refresh   Esc back", ""
        elif self.board_folder or self.messages.history is not None:
            help_line, where = "↑↓ scroll   r refresh   Esc back", ""
        elif self.picker is not None:
            folders = HELP_FOLDERS if self.picker.browsing else HELP_RECENT
            asking = HELP_NAME if self.picker.typed_first else HELP_MODEL
            plain = asking if self.picker.typed_choice else HELP_PICK
            help_line, where = (folders if self.picker.browse else plain), ""
        if self._pending_approvals and not (
            self.approval or self.ask_box or self.usage or self.messages.history or self.picker
        ):
            n = len(self._pending_approvals)
            help_line = f"◆ {n} team approval{'s' if n != 1 else ''} pending · press A to review"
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
        if tmux.inside:
            client = tmux.beside(key)
            if client is None:
                self.say("couldn't bring that pane over")
                return
            self.went_beside(tmux, client)
            return
        pane = tmux.show(key)
        if pane is None:
            self.say("couldn't find that pane in tmux")
            return
        self.attach(tmux, pane, key, fd, saved)

    def start(self, fd: int, saved: list[Any] | None) -> None:
        """Carry out a start asked for in the picker: a new tmux pane running it."""
        choice, self.start_with = self.start_with, None
        tmux = self.tmux
        if tmux is None or choice is None:
            return
        line = shell_line(choice.command)
        if line is None:
            self.say(f"can't find {choice.command[0]} on your PATH")
            return
        retained = ""
        if choice.worktree:
            try:
                choice.worktree.create()
            except worktrees.WorktreeError as exc:
                self.say(f"cannot create worktree: {exc}")
                return
            line = choice.worktree.guard(line)
            self.say(f"created {choice.worktree.description}")
            retained = f", kept {choice.worktree.branch} (git worktree list)"
        spec = choice.team_lead
        on_pane = (
            (lambda pane_id, run: self._register_team_lead(spec, pane_id, Tmux(run=run)))
            if spec is not None
            else None
        )
        start = Start(
            line,
            choice.cwd,
            choice.env,
            parent=choice.parent,
            role=choice.role,
            team=choice.team,
            launch=choice.launch,
            on_pane=on_pane,
        )
        if tmux.inside:
            client = tmux.start_beside(
                start, parent=choice.parent, role=choice.role, team=choice.team
            )
            if client is None:
                self.say("couldn't start it beside caseback" + retained)
                return
            if choice.team_lead is not None and tmux.staged:
                self._register_team_lead(choice.team_lead, tmux.staged, tmux)
            self.went_beside(tmux, client)
        elif self.move is not None:
            # caseback reopens in tmux, with the session beside it; this one ends
            self.screen(on=False, fd=fd, saved=saved)
            tmux.unbind_back()
            quit_signal = signal.signal(signal.SIGQUIT, signal.SIG_DFL)
            self.finish_loading()  # this process is about to be replaced
            self.save_marks()
            restarting = dict(self.restarting)
            self.let_go()  # a restart under way can't be finished from the new process
            self.move(start)  # returns only if it couldn't
            self.restarting.update(restarting)  # so this one still finishes them
            for r in restarting.values():
                tmux.keep_open(r.pane, keep=True)
            signal.signal(signal.SIGQUIT, quit_signal)
            self.screen(on=True, fd=fd, saved=saved)
            self.say("couldn't move into tmux" + retained)
        else:
            pane = tmux.start_window(
                start, parent=choice.parent, role=choice.role, team=choice.team
            )
            if pane is None:
                self.say("couldn't start it in tmux" + retained)
                return
            if choice.team_lead is not None:
                self._register_team_lead(choice.team_lead, pane.id, tmux)
            self.attach(tmux, pane, None, fd, saved)

    def went_beside(self, tmux: Tmux, client: str) -> None:
        """A session is now on caseback's right, and you are in it."""
        self.away = client
        key_name = BACK_KEY_NAME if tmux.bind_back(client) else f"{tmux.prefix()} ;"
        self.back_key = f"{key_name} or a click on caseback"
        # caseback's own footer says so: a tmux message would stop the panes drawing

    def attach(
        self, tmux: Tmux, pane: Pane, key: str | None, fd: int, saved: list[Any] | None
    ) -> None:
        """Hand this terminal to tmux, showing `pane`, until you detach."""
        prefix = tmux.prefix()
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
            if key is not None:
                self.look_at(key)
            self.back(key)
            self.refresh(time.time())

    def screen(self, *, on: bool, fd: int, saved: list[Any] | None) -> None:
        """Take over the terminal for the live view, or give it back."""
        self._screen_lines = []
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
    def _has_busy_spinner(self) -> bool:
        return self.animate and any(s.status is Status.BUSY for s in self.sessions)

    def run(self) -> None:
        fd = sys.stdin.fileno()
        interactive = sys.stdin.isatty()
        saved = termios.tcgetattr(fd) if interactive else None

        def on_term(signum: int, frame: FrameType | None) -> None:
            raise SystemExit(128 + signum)

        def on_winch(signum: int, frame: FrameType | None) -> None:
            self._resized = True

        def on_stop(signum: int, frame: FrameType | None) -> None:
            """Ctrl-Z: give the terminal back as it was, stop, and take it again on `fg`."""
            with contextlib.suppress(OSError, termios.error):
                self.screen(on=False, fd=fd, saved=saved)
            signal.signal(signal.SIGTSTP, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTSTP)  # stops here until continued
            signal.signal(signal.SIGTSTP, on_stop)
            with contextlib.suppress(OSError, termios.error):
                self.screen(on=True, fd=fd, saved=saved)
            self._dirty = True

        previous = signal.signal(signal.SIGTERM, on_term)
        previous_hup = signal.signal(signal.SIGHUP, on_term)  # terminal or pane closed
        previous_winch = signal.signal(signal.SIGWINCH, on_winch)
        # Ctrl-\\ is the way back from a session; pressed here, it mustn't quit caseback
        previous_quit = signal.signal(signal.SIGQUIT, signal.SIG_IGN)
        previous_stop = signal.signal(signal.SIGTSTP, on_stop) if interactive else None
        self.screen(on=True, fd=fd, saved=saved)
        try:
            self._start_async_refresh(time.time())  # draw at once; the cards follow
            tick = 0
            next_refresh = time.time() + self.interval
            last_second = -1
            frame, view = self.draw(tick)
            while True:
                now = time.time()
                notice = ""
                while not self.messages.notices.empty():
                    notice = self.messages.notices.get_nowait()
                if notice:
                    self.say(clean(notice))
                    if self.messages.history is not None:
                        self.messages.open_history(reset_scroll=False)
                if self._consume_async_refresh():
                    next_refresh = now + self.interval
                elif now >= next_refresh:
                    self._start_async_refresh(now)
                    next_refresh = now + self.interval
                if self.flash and now >= self.flash_until:
                    self.flash = ""
                    self._dirty = True
                if self.hold_until and now >= self.hold_until:
                    self.hold_until = 0.0
                    self._dirty = True
                second = int(now)
                need_draw = (
                    self._dirty
                    or self._resized
                    or self._has_busy_spinner()
                    or (self.animate and second != last_second)
                )
                if need_draw:
                    if self._resized:
                        self._screen_lines = []
                        self._resized = False
                    last_second = second
                    frame, view = self.draw(tick)
                    if self._has_busy_spinner():
                        tick += 1
                timeout = FRAME_SECONDS if self._has_busy_spinner() else min(1.0, self.interval)
                try:
                    ready, _, _ = select.select([sys.stdin] if interactive else [], [], [], timeout)
                except InterruptedError:
                    continue
                if ready and not self.handle_keys(read_keys(fd), frame, view):
                    return
                if self.jump_to:
                    self.jump(fd, saved)
                    next_refresh = time.time() + self.interval
                if self.start_with:
                    if self.start_with.worktree:
                        self.say(f"creating worktree {self.start_with.worktree.description}")
                        frame, view = self.draw(tick)
                    self.start(fd, saved)
                    self._start_async_refresh(time.time())
                    next_refresh = time.time() + self.interval
        except KeyboardInterrupt:
            pass
        finally:
            with contextlib.suppress(OSError, termios.error):  # the terminal may have gone
                self.screen(on=False, fd=fd, saved=saved)
            self.save_marks()
            self.let_go()
            if self.tmux:
                self.tmux.leave()
            self.finish_loading()
            signal.signal(signal.SIGTERM, previous)
            signal.signal(signal.SIGHUP, previous_hup)
            signal.signal(signal.SIGWINCH, previous_winch)
            signal.signal(signal.SIGQUIT, previous_quit)
            if previous_stop is not None:
                signal.signal(signal.SIGTSTP, previous_stop)
