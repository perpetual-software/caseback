"""Shared I/O and parsing helpers for agent adapters.

Any built-in or third-party adapter can reuse these for incremental JSONL
transcript reading, ISO-8601 timestamps, sparkline pruning, and atomic cache
files under `$XDG_CACHE_HOME/caseback/<agent>/`.
"""

from __future__ import annotations

import json
import os
import threading
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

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

    Tracks the byte offset of the last complete newline-terminated line. If the
    file shrinks (rewritten or truncated), `on_reset` is invoked and reading
    restarts from byte 0.
    """

    def __init__(self, path: Path, on_reset: Callable[[], None] | None = None) -> None:
        self.path = path
        self.offset = 0
        self._on_reset = on_reset

    def reset(self) -> None:
        self.offset = 0

    def read_lines(self) -> list[bytes]:
        """Return newly appended complete lines since the last call."""
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.offset:
            self.offset = 0
            if self._on_reset is not None:
                self._on_reset()
        if size == self.offset:
            return []
        try:
            with self.path.open("rb") as fh:
                fh.seek(self.offset)
                data = fh.read(size - self.offset)
        except OSError:
            return []
        end = data.rfind(b"\n")
        if end < 0:
            return []  # incomplete line; wait for the newline
        self.offset += end + 1
        return data[: end + 1].splitlines()
