"""What a session's folder has changed and not committed, for its details view.

Read with `git diff --numstat HEAD` (staged and unstaged changes against the last
commit) and `git ls-files --others --exclude-standard` (new files not yet added), only
while a session's details are open, at most every `FRESH_SECONDS`, off the main thread.

git is told not to run anything settings could add to a diff (external diff tools, text
conversion, a file-system monitor, a pager, and the clean and process commands of every
filter configured, such as Git LFS's), and not to take its optional locks or rewrite its
index, so an agent committing at the same moment isn't held up by caseback. With filters
off, a filtered file's lines are counted as they are on disk.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

COMMIT_REF = re.compile(r"^[0-9a-f]{7,64}$")

FRESH_SECONDS = 15.0
TIMEOUT = 3.0
SAFE = [
    "git", "--no-pager", "--no-optional-locks",
    "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
    "-c", "diff.autoRefreshIndex=false",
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


def _git(folder: str, *args: str, settings: Sequence[str] = ()) -> str | None:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    try:
        done = subprocess.run(
            [*SAFE, *settings, "-C", folder, *args], capture_output=True, text=True,
            errors="replace", timeout=TIMEOUT, stdin=subprocess.DEVNULL, env=env, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def filters_off(folder: str) -> list[str]:
    """Settings that switch off every filter configured for the folder (reading the
    configuration runs nothing): blank clean, process and smudge commands."""
    names = _git(folder, "config", "--name-only", "--get-regexp", r"^filter\..+\.") or ""
    return filter_settings(names.splitlines())


def filter_settings(names: Iterable[str]) -> list[str]:
    """Override all commands for the filter drivers named in Git's configuration."""
    off: list[str] = []
    for driver in sorted({key.rsplit(".", 1)[0] for key in names if key}):
        for part in ("clean", "process", "smudge"):
            off += ["-c", f"{driver}.{part}="]
        off += ["-c", f"{driver}.required=false"]
    return off


def parse_numstat(text: str) -> dict[str, tuple[int, int]]:
    """`-z` numstat: `12\t3\tpath` records ending in NUL; binary files (`-\t-`) count
    as 0."""
    out: dict[str, tuple[int, int]] = {}
    for record in text.split("\0"):
        parts = record.split("\t", 2)
        if len(parts) != 3 or not parts[2]:
            continue
        added, removed, path = parts
        out[path] = (int(added) if added.isdigit() else 0, int(removed) if removed.isdigit() else 0)
    return out


def read(folder: str, now: float | None = None, *, base: str = "HEAD") -> Changes | None:
    """The folder's changes relative to `base` (default: uncommitted changes against HEAD);
    None if it isn't in a git repository with that commit, or git isn't there."""
    ref = base if base == "HEAD" or COMMIT_REF.fullmatch(base) else "HEAD"
    off = filters_off(folder)
    stat = _git(folder, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                "--numstat", "-z", "--relative", ref, settings=off)  # fmt: skip
    if stat is None:
        return None
    others = _git(folder, "ls-files", "-z", "--others", "--exclude-standard", settings=off)
    new = tuple(path for path in (others or "").split("\0") if path)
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

    def fresh(self, folder: str, now: float) -> Changes | None:
        """What `folder` holds now: read here and then, unless a read is under
        `FRESH_SECONDS` old. For a prompt about its changes, where a guess won't do."""
        with self._lock:
            known = self.found.get(folder)
        if known is not None and now - known.at < FRESH_SECONDS:
            return known
        changes: Changes | None = self.read(folder)  # type: ignore[operator]
        with self._lock:
            self.found[folder] = changes
            self._asked[folder] = now
        return changes

    def _read(self, folder: str) -> None:
        changes = self.read(folder)  # type: ignore[operator]
        with self._lock:
            self.found[folder] = changes
