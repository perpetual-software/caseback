"""Finds running `agy` sessions, the folder each runs in and its conversation.

A running session holds a lock on `presence/<conversation id>.lock` (see
`caseback.agents.locked`). A session that hasn't had a message yet has none.
Only interactive sessions count: an `agy` with a terminal, not a one-off command
such as `agy usage` (which caseback itself runs) or `agy --print`.
"""

from __future__ import annotations

from pathlib import Path

from caseback.agents import locked
from caseback.agents.locked import Process, Run, run_command

__all__ = ["Process", "find", "run_command"]

COMMAND = "agy"
# `agy <subcommand>` does one job and exits; so do --print runs
SUBCOMMANDS = frozenset({
    "acp", "agent", "agents", "changelog", "conversations", "help", "install", "mcp", "models",
    "mic-serve", "remote-control", "usage",
})  # fmt: skip
ONE_OFF_FLAGS = frozenset({"-p", "--print", "--prompt", "-h", "--help", "--version"})


def is_session(argv: list[str]) -> bool:
    return not ((len(argv) > 1 and argv[1] in SUBCOMMANDS) or ONE_OFF_FLAGS & set(argv))


def find(presence: Path, run: Run | None = None, proc: Path = Path("/proc")) -> list[Process]:
    """Every running `agy` session, oldest first."""
    return locked.find(
        presence, command=COMMAND, is_session=is_session, run=run or run_command, proc=proc
    ).sessions
