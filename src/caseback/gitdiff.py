"""What a session's folder has changed and not committed, for its details view.

Read with `git diff --numstat HEAD` (staged and unstaged changes against the last
commit) and `git ls-files --others --exclude-standard` (new files not yet added), only
while a session's details are open, at most every `FRESH_SECONDS`, off the main thread.

git is told not to run anything a repository's settings could add to a diff (external
diff tools, text conversion, a file-system monitor, a pager), and not to take its
optional locks or rewrite its index, so an agent committing at the same moment isn't
held up by caseback.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import dataclass, field

FRESH_SECONDS = 15.0
TIMEOUT = 3.0
SAFE = [
    "git", "--no-pager", "--no-optional-locks",
    "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
]  # fmt: skip


@dataclass(frozen=True)
class Changes:
    files: dict[str, tuple[int, int]] = field(default_factory=dict)  # path -> (added, removed)
    new: tuple[str, ...] = ()  # untracked files, not ignored
    at: float = 0.0

    @property
    def added(self) -> int:
        return sum(a for a, _ in self.files.values())

    @property
    def removed(self) -> int:
        return sum(r for _, r in self.files.values())


def _git(folder: str, *args: str) -> str | None:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    try:
        done = subprocess.run(
            [*SAFE, "-C", folder, *args], capture_output=True, text=True, timeout=TIMEOUT,
            stdin=subprocess.DEVNULL, env=env, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def parse_numstat(text: str) -> dict[str, tuple[int, int]]:
    """`12\t3\tpath` lines; binary files (`-\t-\tpath`) count as 0."""
    out: dict[str, tuple[int, int]] = {}
    for line in text.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added, removed, path = parts
        out[path] = (int(added) if added.isdigit() else 0, int(removed) if removed.isdigit() else 0)
    return out


def read(folder: str, now: float | None = None) -> Changes | None:
    """The folder's uncommitted changes; None if it isn't in a git repository with a
    commit, or git isn't there."""
    stat = _git(folder, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--numstat",
                "--relative", "HEAD")  # fmt: skip
    if stat is None:
        return None
    others = _git(folder, "ls-files", "--others", "--exclude-standard") or ""
    new = tuple(line for line in others.splitlines() if line)
    return Changes(parse_numstat(stat), new, time.time() if now is None else now)


class Watcher:
    """Reads folders' changes in the background, when asked, at most every so often."""

    def __init__(self, reader: object = None) -> None:
        self.read = reader or read
        self.found: dict[str, Changes | None] = {}
        self._asked: dict[str, float] = {}
        self._lock = threading.Lock()

    def get(self, folder: str, now: float) -> Changes | None:
        """What is known of `folder`, starting a fresh read if that is stale."""
        with self._lock:
            known = self.found.get(folder)
            if now - self._asked.get(folder, 0.0) >= FRESH_SECONDS:
                self._asked[folder] = now
                threading.Thread(target=self._read, args=(folder,), daemon=True).start()
            return known

    def _read(self, folder: str) -> None:
        changes = self.read(folder)  # type: ignore[operator]
        with self._lock:
            self.found[folder] = changes
