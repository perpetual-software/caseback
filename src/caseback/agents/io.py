"""Shared I/O and parsing helpers for agent adapters.

Any built-in or third-party adapter can reuse these for incremental JSONL
transcript reading, ISO-8601 timestamps, sparkline pruning, and atomic cache
files under `$XDG_CACHE_HOME/caseback/<agent>/`.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import IO, Any

SPARK_HISTORY_MINUTES = 120


def parse_timestamp(value: object) -> float:
    """Parse an ISO-8601 timestamp (including trailing `Z`) to epoch seconds, or 0.0."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def prune_sparkline(
    counts: Counter[int], now: float, keep_minutes: int = SPARK_HISTORY_MINUTES
) -> None:
    """Drop sparkline buckets older than `keep_minutes` before `now`."""
    cutoff = int(now // 60) - keep_minutes
    for minute in [m for m in counts if m < cutoff]:
        del counts[minute]


def cache_path(agent_id: str, filename: str) -> Path:
    """Per-agent cache file under `$XDG_CACHE_HOME/caseback/<agent_id>/<filename>`."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "caseback" / agent_id / filename


def read_json(path: Path) -> Any:
    """Read and decode a JSON file, returning None on I/O or decode failure."""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def write_json_atomic(path: Path, data: object) -> None:
    """Write JSON via a sibling temp file and atomic replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


@contextlib.contextmanager
def lock_file(path: Path) -> Iterator[None]:
    """Serialize read-modify-write updates to `path` across processes and threads,
    using a sibling `.lock` file so atomic replaces of `path` stay serialized."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f"{path.name}.lock")
    with lock_path.open("a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def git_branch(cwd: str) -> str:
    """Read the current git branch for `cwd` directly from `.git/HEAD` (read-only, no subprocess).

    Handles normal repos and linked worktrees (`.git` files pointing at a gitdir).
    Returns `""` when `cwd` is not in a git repo, is on a detached HEAD, or can't be read.
    """
    if not cwd:
        return ""
    try:
        current = Path(cwd)
    except (OSError, ValueError):
        return ""
    for folder in (current, *current.parents):
        dotgit = folder / ".git"
        try:
            if dotgit.is_dir():
                head = dotgit / "HEAD"
            elif dotgit.is_file():
                line = dotgit.read_text(errors="ignore").splitlines()[0].strip()
                if not line.startswith("gitdir:"):
                    return ""
                target = Path(line[len("gitdir:") :].strip())
                head = (target if target.is_absolute() else folder / target) / "HEAD"
            else:
                continue
            content = head.read_text(errors="ignore").strip()
        except (OSError, IndexError):
            return ""
        prefix = "ref: refs/heads/"
        return content[len(prefix) :] if content.startswith(prefix) else ""
    return ""


class JsonlTail:
    """Incremental line reader for append-only JSONL files.

    Tracks the byte offset of the last complete newline-terminated line. If the file
    is rewritten (it shrank, it was replaced by another file, or the last line read is
    no longer where it was), `on_reset` is invoked and reading restarts from byte 0: an
    agent that tidies its transcript may rewrite it, and grow it past where caseback
    had read, between two looks.
    """

    MARK = 2048  # how much of the last line's start and end is checked to be still there

    def __init__(self, path: Path, on_reset: Callable[[], None] | None = None) -> None:
        self.path = path
        self.offset = 0
        self._on_reset = on_reset
        self._file: tuple[int, int] | None = None  # (device, inode) last read
        self._last = (0, b"", b"")  # the last line read: where it starts, its start, its end

    def reset(self) -> None:
        self.offset, self._file, self._last = 0, None, (0, b"", b"")

    def read_lines(self) -> list[bytes]:
        """Return newly appended complete lines since the last call."""
        try:
            st = self.path.stat()
        except OSError:
            return []
        size, file = st.st_size, (st.st_dev, st.st_ino)
        if size < self.offset or (self._file is not None and file != self._file):
            self._restart()
        if size == self.offset:
            self._file = file
            return []
        try:
            with self.path.open("rb") as fh:
                if not self._still_there(fh):  # rewritten in place
                    self._restart()
                fh.seek(self.offset)
                data = fh.read(size - self.offset)
        except OSError:
            return []
        self._file = file
        end = data.rfind(b"\n")
        if end < 0:
            return []  # incomplete line; wait for the newline
        lines = data[: end + 1].splitlines()
        last_start = self.offset + data.rfind(b"\n", 0, end) + 1
        last = data[last_start - self.offset : end + 1]
        self.offset += end + 1
        self._last = (last_start, last[: self.MARK], last[-self.MARK :])
        return lines

    def _still_there(self, fh: IO[bytes]) -> bool:
        start, head, tail = self._last
        if not head:
            return True
        fh.seek(start)
        if fh.read(len(head)) != head:
            return False
        fh.seek(self.offset - len(tail))
        return fh.read(len(tail)) == tail

    def _restart(self) -> None:
        self.reset()
        if self._on_reset is not None:
            self._on_reset()
