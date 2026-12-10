"""Finds running `agy` sessions, the folder each runs in and its conversation.

A running session holds a lock on `presence/<conversation id>.lock` (see
`caseback.agents.locked`). A session that hasn't had a message yet has none.
Only interactive sessions count: an `agy` with a terminal, not a one-off command
such as `agy usage` (which caseback itself runs) or `agy --print`.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from caseback.agents import locked
from caseback.agents.locked import Process, Run, run_command

__all__ = ["Process", "find", "run_command"]

COMMAND = "agy"
# `agy <subcommand>` does one job and exits; so do --print runs
SUBCOMMANDS = frozenset({
    "acp", "agent", "agents", "changelog", "conversations", "help", "install", "login", "logout",
    "mcp", "models", "mic-serve", "plugin", "plugins", "remote-control", "update", "usage",
})  # fmt: skip
ONE_OFF_FLAGS = frozenset({"-p", "--print", "--prompt", "-h", "--help", "--version"})


PROMPT_FLAGS = ("-i", "--prompt-interactive")


def _options(argv: Sequence[str]) -> list[str]:
    """`argv` up to the initial prompt. caseback reads argv from `ps`, split at spaces, so
    the prompt's words would otherwise read as options: `-p` in it as `--print`, say."""
    out: list[str] = []
    for arg in argv:
        if (
            arg == "--"
            or arg in PROMPT_FLAGS
            or arg.startswith(tuple(f"{f}=" for f in PROMPT_FLAGS))
        ):
            break
        out.append(arg)
    return out


def is_session(argv: Sequence[str]) -> bool:
    options = _options(argv)
    return not ((len(options) > 1 and options[1] in SUBCOMMANDS) or ONE_OFF_FLAGS & set(options))


def read_only(argv: Sequence[str]) -> bool:
    """Started in plan mode (`--mode=plan` or `--mode plan`), as caseback starts read-only roles."""
    mode = ""
    args = iter(_options(argv)[1:])
    for arg in args:
        if arg == "--mode":
            mode = next(args, "")
        elif arg.startswith("--mode="):
            mode = arg.split("=", 1)[1]
    return mode == "plan"


def find(presence: Path, run: Run | None = None, proc: Path = Path("/proc")) -> list[Process]:
    """Every running `agy` session, oldest first."""
    return locked.find(
        presence, command=COMMAND, is_session=is_session, run=run or run_command, proc=proc
    ).sessions
