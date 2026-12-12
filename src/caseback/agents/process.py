"""Helpers any adapter can use to check on, or end, an agent's process."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path

Run = Callable[[Sequence[str]], str]
Kill = Callable[[int, int], None]
# The session's own process started a little before it recorded the session (Claude Code
# can take several seconds to start up). A process on a reused pid started after the
# original ended, so after the record: only a second or two of rounding is allowed that way.
SLOW_START_SECONDS = 120
LATER_START_SECONDS = 3


def pid_alive(pid: int) -> bool:
    """True if a process with this pid exists (POSIX)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)  # signal 0: existence check only
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


def program_path(program: str) -> Path | None:
    """The file `program` on PATH runs, with links followed; None if it isn't there."""
    found = shutil.which(program)
    if found is None:
        return None
    try:
        return Path(found).resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def replaced_since(program: str, started_at: float, slack: float = 60) -> bool:
    """True if `program` on PATH was installed or replaced after `started_at`.

    A hint that a session started then runs an older copy: an update replaces the
    program (or the link to it) but not the processes already running.
    """
    found = shutil.which(program)
    path = program_path(program)
    if found is None or path is None or started_at <= 0:
        return False
    try:
        changed = max(Path(found).lstat().st_mtime, path.stat().st_mtime)
    except OSError:
        return False
    return changed > started_at + slack


def elapsed(text: str) -> float:
    """`ps` elapsed time, `[[dd-]hh:]mm:ss`, as seconds."""
    days, _, clock = text.strip().rpartition("-")
    seconds = 0.0
    for part in clock.split(":"):
        seconds = seconds * 60 + float(part)
    return seconds + (float(days) * 86400 if days else 0.0)


def run_ps(args: Sequence[str]) -> str:
    try:
        return subprocess.run(
            list(args), capture_output=True, text=True, errors="replace", timeout=5, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def start_time(pid: int, *, run: Run = run_ps, now: float | None = None) -> float | None:
    """When process `pid` started (epoch seconds), or None if it can't be told."""
    when = run(["ps", "-o", "etime=", "-p", str(pid)]).strip() if pid > 0 else ""
    try:
        return (time.time() if now is None else now) - elapsed(when) if when else None
    except ValueError:
        return None


def same_start(session_started: float, process_started: float) -> bool:
    """A session that says it started at `session_started` can be the process started at
    `process_started` (it says so a little after the process starts: up to
    `SLOW_START_SECONDS`; and clocks read to the second)."""
    return -SLOW_START_SECONDS <= process_started - session_started <= LATER_START_SECONDS


def descends_from(pid: int, ancestor: int, *, run: Run = run_ps) -> bool:
    """True if `pid` is `ancestor` or a descendant of `ancestor` in the process tree."""
    if pid <= 0 or ancestor <= 0:
        return False
    return pid == ancestor or ancestor in ancestors(pid, run=run)


def ancestors(pid: int, *, run: Run = run_ps) -> list[int]:
    """`pid`'s parent, its parent's parent, and so on, nearest first, short of pid 1."""
    if pid <= 0:
        return []
    parents: dict[int, int] = {}
    for line in run(["ps", "-eo", "pid=,ppid="]).splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            parents[int(parts[0])] = int(parts[1])
    found: list[int] = []
    cur = parents.get(pid, 0)
    while cur > 1 and cur not in found:
        found.append(cur)
        cur = parents.get(cur, 0)
    return found


def in_foreground(pid: int, *, run: Run = run_ps) -> bool:
    """True if `pid` is in its terminal's foreground process group: what is typed in that
    terminal goes to it, not to a shell or another program it is running there."""
    if pid <= 0:
        return False
    parts = run(["ps", "-o", "pgid=,tpgid=", "-p", str(pid)]).split()
    return len(parts) == 2 and parts[0].isdigit() and parts[0] == parts[1]


def memory(pids: Sequence[int]) -> dict[int, int]:
    """Each process's resident memory in bytes, from `ps`; those it can't tell are left out."""
    wanted = [str(p) for p in pids if p > 0]
    if not wanted:
        return {}
    out: dict[int, int] = {}
    for line in run_ps(["ps", "-o", "pid=,rss=", "-p", ",".join(wanted)]).splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            out[int(parts[0])] = int(parts[1]) * 1024  # rss is in KiB
    return out


def end(
    pid: int,
    *,
    program: str,
    started_at: float,
    run: Run = run_ps,
    kill: Kill = os.kill,
    now: float | None = None,
) -> str | None:
    """Ask a session's process to stop with SIGTERM, the polite way to ask a program to quit.

    Only if it is still that session: the program is `program` and it started when the
    session did. pids are reused, so a pid alone could name some other process by now.
    Returns None once asked, else why not.
    """
    why_not = _not_the_session(pid, program, started_at, run, now)
    if why_not:
        return why_not
    try:
        kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "it has already ended"
    except PermissionError:
        return "it isn't yours to close"
    except OSError as exc:
        return f"couldn't close it: {exc.strerror or exc}"
    return None


def _not_the_session(
    pid: int, program: str, started_at: float, run: Run, now: float | None
) -> str | None:
    if pid <= 0:
        return "it has no process caseback knows of"
    out = run(["ps", "-o", "etime=,comm=", "-p", str(pid)]).strip()
    if not out:
        return "it has already ended"
    when, _, command = out.partition(" ")
    try:
        started = (time.time() if now is None else now) - elapsed(when)
    except ValueError:
        return "couldn't check its process"
    same = Path(command.strip()).name == program
    if not same or not same_start(started_at, started):
        return "its process isn't the session's any more"
    return None
