"""Sessions lost when the machine or tmux restarted, for `u` to start again.

While the live view runs, it keeps a list of the running sessions it could restart
(`R`) in its own cache (`~/.cache/caseback/live/running.json`), saying when it last
saw them. When it starts, the ones on that list that aren't running now were lost if
the machine booted after that, or, for one in tmux, if the tmux server started after
that or isn't running: a session you closed yourself, with the machine and tmux
carrying on, isn't. `u` starts each lost one again
in a tmux window of its own, with its agent's resume command, made afresh from the
agent and the conversation's id, never read from the file.
"""

from __future__ import annotations

import contextlib
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from caseback.agents.io import read_json, write_json_atomic

KEEP_LOST_SECONDS = 3 * 86400  # how long lost sessions are offered
SAVE_EVERY_SECONDS = 60  # how stale "last seen running" may get


@dataclass(frozen=True)
class Kept:
    """A session to start again: whose, which conversation, where."""

    agent: str
    session_id: str
    cwd: str
    title: str = ""
    in_tmux: bool = False

    @property
    def key(self) -> str:
        return f"{self.agent}:{self.session_id}"


def booted_at() -> float:
    """When the machine started, from the clocks (no command run): a monotonic clock
    that counts sleep too (Linux's boot time; macOS's monotonic one does)."""
    clock = getattr(time, "CLOCK_BOOTTIME", None) if sys.platform.startswith("linux") else None
    try:
        since = time.clock_gettime(clock if clock is not None else time.CLOCK_MONOTONIC)
    except (OSError, AttributeError):
        return 0.0
    return time.time() - since


@dataclass
class Saved:
    saved_at: float = 0.0
    running: tuple[Kept, ...] = ()
    lost: tuple[Kept, ...] = ()
    lost_at: float = 0.0


def load(path: Path | None) -> Saved:
    data = read_json(path) if path is not None else None
    if not isinstance(data, dict):
        return Saved()
    return Saved(
        _number(data.get("saved_at")),
        _kept(data.get("running")),
        _kept(data.get("lost")),
        _number(data.get("lost_at")),
    )


def save(path: Path | None, saved: Saved) -> None:
    if path is None:
        return
    data = {
        "saved_at": saved.saved_at,
        "running": [asdict(k) for k in saved.running],
        "lost": [asdict(k) for k in saved.lost],
        "lost_at": saved.lost_at,
    }
    with contextlib.suppress(OSError):
        write_json_atomic(path, data)


def lost(
    saved: Saved, running: set[str], *, now: float, booted: float, tmux_started: float | None
) -> Saved:
    """`saved` as caseback starts: the sessions it saw that a restart has ended, added
    to any lost before and not yet started again. `tmux_started` is None when no tmux
    server is running."""
    at = saved.saved_at
    tmux_gone = tmux_started is None or tmux_started > at
    found = [
        k for k in saved.running
        if at and k.key not in running and (booted > at or (k.in_tmux and tmux_gone))
    ]  # fmt: skip
    earlier = list(saved.lost) if now - saved.lost_at < KEEP_LOST_SECONDS else []
    keys = {k.key for k in found}
    lost_now = tuple(found + [k for k in earlier if k.key not in keys and k.key not in running])
    return Saved(saved.saved_at, saved.running, lost_now, now if found else saved.lost_at)


def _number(value: object) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _kept(value: object) -> tuple[Kept, ...]:
    out: list[Kept] = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        agent, session_id, cwd, title = (
            item.get(k) for k in ("agent", "session_id", "cwd", "title")
        )
        fields = (agent, session_id, cwd, title)
        if not all(isinstance(f, str) and len(f) < 4096 for f in fields):
            continue
        if agent and session_id and cwd:
            out.append(Kept(str(agent), str(session_id), str(cwd), str(title),
                            in_tmux=item.get("in_tmux") is True))  # fmt: skip
    return tuple(out)
