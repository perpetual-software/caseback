"""Opt-in, local Git worktrees for routed tasks. Never remove a checkout or a branch."""

from __future__ import annotations

import contextlib
import fcntl
import os
import secrets
import shlex
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep

from caseback.gitdiff import SAFE, filter_settings

# A calling shell or a long-lived tmux server may point Git at a different checkout.
GIT_PATHS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)


class WorktreeError(Exception):
    """The isolated task must not fall back to the original folder."""


def _git(folder: Path, *args: str, settings: tuple[str, ...] = ()) -> str:
    env = {k: v for k, v in os.environ.items() if k not in GIT_PATHS}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    command = [
        *SAFE,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "submodule.recurse=false",
        *settings,
        "-C",
        str(folder),
        *args,
    ]
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env=env, check=False
        )
    except FileNotFoundError as exc:
        raise WorktreeError("creating a worktree needs git on PATH") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorktreeError(f"git {args[0]} failed: {exc}") from exc
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip().splitlines()
        raise WorktreeError(detail[-1] if detail else f"git {args[0]} failed")
    return os.fsdecode(result.stdout).removesuffix("\n")


@contextlib.contextmanager
def _registration_lock(source: Path) -> Iterator[None]:
    """Keep concurrent Git adds from reading each other's half-written commondir."""
    # All linked checkouts share this directory. Lock its descriptor so separate
    # Caseback processes coordinate without leaving lock files in the repository.
    common = source / _git(source, "rev-parse", "--git-common-dir")
    fd = os.open(common, os.O_RDONLY | os.O_DIRECTORY)
    try:
        deadline = monotonic() + 60
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    raise WorktreeError(
                        "timed out waiting for another worktree registration"
                    ) from None
                sleep(0.05)
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Worktree:
    source: Path
    path: Path
    cwd: Path
    branch: str
    commit: str

    @property
    def description(self) -> str:
        return f"{self.branch} from {self.commit[:10]} in {self.path}"

    def create(self) -> None:
        """Reserve a private worktree directory and check out only the pinned commit."""
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.path.mkdir(mode=0o700)
        except OSError as exc:
            raise WorktreeError(f"cannot create worktree: {exc}") from exc
        try:
            with _registration_lock(self.source):
                _git(
                    self.source,
                    "worktree",
                    "add",
                    "--no-checkout",
                    "--no-track",
                    "-b",
                    self.branch,
                    str(self.path),
                    self.commit,
                )
            # Only populate the checkout Git just registered for this task.
            if (
                _git(self.path, "rev-parse", "--show-toplevel", "HEAD")
                != f"{self.path}\n{self.commit}"
            ):
                raise WorktreeError("unexpected worktree path or starting commit")
            # Resolve filters in the NEW worktree: conditional includes may depend
            # on its path or branch. read-tree populates its new index and files.
            names = _git(self.path, "config", "--null", "--name-only", "--list")
            filters = filter_settings(k for k in names.split("\0") if k.startswith("filter."))
            _git(self.path, "read-tree", "-m", "-u", "HEAD", settings=tuple(filters))
            if not self.cwd.is_dir() or self.cwd.resolve() != self.cwd:
                raise WorktreeError("the task folder is missing or redirects outside the checkout")
        except (OSError, RuntimeError, WorktreeError) as exc:
            with contextlib.suppress(OSError):
                self.path.rmdir()  # only if still empty
            raise WorktreeError(f"{exc} (check {self.branch} and {self.path})") from exc

    def guard(self, line: str) -> str:
        """tmux can fall back to another directory if the requested one disappears."""
        gitfile = shlex.quote(str(self.path / ".git"))
        cwd = shlex.quote(str(self.cwd))
        return f"unset {' '.join(GIT_PATHS)}; test -f {gitfile} && cd {cwd} || exit 1; {line}"


def plan(cwd: str, *, root_dir: str | Path | None = None) -> Worktree:
    """Validate without writing, including when called for --dry-run."""
    try:
        folder = Path(cwd).resolve(strict=True)
        root = Path(_git(folder, "rev-parse", "--show-toplevel")).resolve(strict=True)
        relative = folder.relative_to(root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorktreeError(f"cannot determine the Git working tree: {exc}") from exc
    if not root_dir and root == root.parent:
        raise WorktreeError("the repository has no parent for a sibling worktree")
    try:
        commit = _git(root, "rev-parse", "--verify", "HEAD^{commit}")
    except WorktreeError as exc:
        raise WorktreeError(f"a worktree needs a commit at HEAD ({exc})") from exc
    if relative.parts:
        try:
            kind = _git(root, "cat-file", "-t", f"{commit}:{relative.as_posix()}")
        except WorktreeError:
            kind = ""
        if kind != "tree":
            raise WorktreeError(f"{relative} is not a tracked folder in HEAD")
    token = secrets.token_hex(5)
    if root_dir:
        try:
            base = Path(root_dir).expanduser()
            if not base.is_absolute():
                raise ValueError("worktree_root must be an absolute path")
            path = base.resolve() / root.name / f"caseback-{token}"
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorktreeError(f"invalid worktree_root: {exc}") from exc
    else:
        path = root.with_name(f"{root.name}-caseback-{token}")
    return Worktree(root, path, path / relative, f"caseback/{token}", commit)
