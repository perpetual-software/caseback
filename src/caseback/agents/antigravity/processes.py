"""Finds running `agy` processes, the folder each runs in and its conversation.

Only interactive sessions count: an `agy` with a terminal, not a one-off command
such as `agy usage` (which caseback itself runs) or `agy --print`.

A running session holds a lock on `presence/<conversation id>.lock`; the file
stays after the session ends, so only a held lock counts. A session that hasn't
had a message yet has no conversation. On Linux the answers come from `/proc`;
elsewhere from one `lsof` call, made only when `agy` is running.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

COMMAND = "agy"
# `agy <subcommand>` does one job and exits; so do --print runs
SUBCOMMANDS = frozenset({
    "acp", "agent", "agents", "changelog", "conversations", "help", "install", "mcp", "models",
    "mic-serve", "remote-control", "usage",
})  # fmt: skip
ONE_OFF_FLAGS = frozenset({"-p", "--print", "--prompt", "-h", "--help", "--version"})

Run = Callable[[Sequence[str]], str]


@dataclass(frozen=True)
class Process:
    pid: int
    started_at: float  # epoch seconds
    cwd: str
    conversation_id: str  # "" until the first message


def run_command(args: Sequence[str]) -> str:
    try:
        return subprocess.run(
            list(args), capture_output=True, text=True, timeout=5, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def find(presence: Path, run: Run | None = None, proc: Path = Path("/proc")) -> list[Process]:
    """Every running `agy` session, oldest first."""
    run = run or run_command
    now = time.time()
    found: dict[int, tuple[int, float]] = {}  # pid -> (parent pid, started at)
    one_offs: set[int] = set()  # agy processes that aren't sessions, nor their helpers
    for line in run(["ps", "-axo", "pid=,ppid=,tty=,etime=,args="]).splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        argv = parts[4].split()
        if not argv or Path(argv[0]).name != COMMAND:
            continue
        try:
            pid, parent, started = int(parts[0]), int(parts[1]), now - elapsed(parts[3])
        except ValueError:
            continue
        found[pid] = (parent, started)
        no_terminal = parts[2].strip("?-") == ""
        if no_terminal or (len(argv) > 1 and argv[1] in SUBCOMMANDS) or ONE_OFF_FLAGS & set(argv):
            one_offs.add(pid)
    # agy's own helper processes have an agy parent; only the session itself counts
    pids = sorted(
        pid for pid, (parent, _) in found.items() if parent not in found and pid not in one_offs
    )
    if not pids:
        return []
    if proc.is_dir():
        where = {pid: _from_proc(proc / str(pid), presence) for pid in pids}
    else:
        where = _from_lsof(pids, presence, run)
    out = [Process(pid, found[pid][1], *where.get(pid, ("", ""))) for pid in pids]
    return sorted(out, key=lambda p: p.started_at)


def elapsed(text: str) -> float:
    """`ps` elapsed time, `[[dd-]hh:]mm:ss`, as seconds."""
    days, _, clock = text.strip().rpartition("-")
    seconds = 0.0
    for part in clock.split(":"):
        seconds = seconds * 60 + float(part)
    return seconds + (float(days) * 86400 if days else 0.0)


def _conversation(path: str, presence: Path) -> str:
    p = Path(path)
    if p.suffix != ".lock" or p.parent.name != presence.name:
        return ""
    if p.parent == presence or p.parent.resolve() == presence.resolve():
        return p.stem
    return ""


def _from_proc(folder: Path, presence: Path) -> tuple[str, str]:
    try:
        cwd = str((folder / "cwd").readlink())
    except OSError:
        cwd = ""
    conversation = ""
    try:
        for fd in (folder / "fd").iterdir():
            try:
                conversation = _conversation(str(fd.readlink()), presence)
            except OSError:
                continue
            if conversation:
                break
    except OSError:
        pass
    return cwd, conversation


def _from_lsof(pids: list[int], presence: Path, run: Run) -> dict[int, tuple[str, str]]:
    out: dict[int, tuple[str, str]] = {}
    pid, fd = 0, ""
    cwd: dict[int, str] = {}
    conversation: dict[int, str] = {}
    listing = run(["lsof", "-a", "-p", ",".join(map(str, pids)), "-d", "cwd,0-9999", "-Fpfn"])
    for line in listing.splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p":
            pid = int(value) if value.isdigit() else 0
        elif tag == "f":
            fd = value
        elif tag == "n" and pid:
            if fd == "cwd":
                cwd[pid] = value
            elif not conversation.get(pid):
                conversation[pid] = _conversation(value, presence)
    for p in pids:
        out[p] = (cwd.get(p, ""), conversation.get(p, ""))
    return out
