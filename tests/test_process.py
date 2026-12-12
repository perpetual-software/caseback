from __future__ import annotations

import os
import signal
from collections.abc import Sequence
from pathlib import Path

import pytest

from caseback.agents import process

from conftest import NOW

# the real ones: conftest stands in for them in every test, so none reads your own PATH
REAL_PROGRAM_PATH = process.program_path
REPLACED_SINCE = process.replaced_since


def test_elapsed_times() -> None:
    assert process.elapsed("05") == 5
    assert process.elapsed("01:05") == 65
    assert process.elapsed("02:01:05") == 7265
    assert process.elapsed("3-02:01:05") == 3 * 86400 + 7265


class Ps:
    def __init__(self, out: str) -> None:
        self.out = out
        self.asked: list[Sequence[str]] = []

    def __call__(self, args: Sequence[str]) -> str:
        self.asked.append(args)
        return self.out


def ended(out: str, *, pid: int = 42, started_at: float = NOW - 3600) -> tuple[str | None, list]:  # type: ignore[type-arg]
    killed: list[tuple[int, int]] = []
    why = process.end(
        pid, program="claude", started_at=started_at, run=Ps(out),
        kill=lambda p, s: killed.append((p, s)), now=NOW,
    )  # fmt: skip
    return why, killed


def test_the_sessions_own_process_is_asked_to_stop() -> None:
    why, killed = ended("   01:00:02 /Users/me/.local/bin/claude\n")
    assert why is None
    assert killed == [(42, signal.SIGTERM)]


def test_a_session_slow_to_start_is_still_its_process() -> None:
    # Claude Code recorded the session 10s after its process started (seen for real)
    why, killed = ended("01:00:10 /Users/me/.local/bin/claude")
    assert why is None
    assert killed == [(42, signal.SIGTERM)]


@pytest.mark.parametrize(
    ("out", "reason"),
    [
        ("", "already ended"),
        ("01:00:00 /usr/bin/vim", "isn't the session's"),  # the pid was reused
        ("00:05 /Users/me/.local/bin/claude", "isn't the session's"),  # a newer claude
        ("59:55 /Users/me/.local/bin/claude", "isn't the session's"),  # started 5s after
        ("01:03:00 /Users/me/.local/bin/claude", "isn't the session's"),  # far too early
        ("garbage /x/claude", "couldn't check"),
    ],
)
def test_anything_else_is_left_alone(out: str, reason: str) -> None:
    why, killed = ended(out)
    assert why is not None
    assert reason in why
    assert killed == []


def test_no_pid_no_ps() -> None:
    ps = Ps("01:00:00 claude")
    why = process.end(0, program="claude", started_at=NOW, run=ps, kill=lambda p, s: None)
    assert why is not None
    assert ps.asked == []


def test_a_process_that_ends_meanwhile_or_isnt_yours() -> None:
    for error, words in (
        (ProcessLookupError(), "already ended"),
        (PermissionError(), "isn't yours"),
    ):

        def kill(pid: int, sig: int, error: Exception = error) -> None:
            raise error

        why = process.end(
            42, program="claude", started_at=NOW - 3600,
            run=Ps("01:00:00 claude"), kill=kill, now=NOW,
        )  # fmt: skip
        assert why is not None
        assert words in why


def test_a_program_replaced_after_a_session_started_is_noticed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "versions" / "1.2"
    real.parent.mkdir()
    real.write_text("")
    real.chmod(0o755)
    os.utime(real, (1000, 1000))
    link = tmp_path / "bin" / "agent"
    link.parent.mkdir()
    link.symlink_to(real)
    os.utime(link, (5000, 5000), follow_symlinks=False)  # the update switched the link
    monkeypatch.setenv("PATH", str(link.parent))
    monkeypatch.setattr(process, "program_path", REAL_PROGRAM_PATH)
    assert REAL_PROGRAM_PATH("agent") == real
    assert REPLACED_SINCE("agent", started_at=2000)  # started before the switch
    assert not REPLACED_SINCE("agent", started_at=4990)  # within a minute: the same install
    assert not REPLACED_SINCE("agent", started_at=6000)
    assert not REPLACED_SINCE("agent", started_at=0)  # unknown start
    assert not REPLACED_SINCE("missing", started_at=2000)
    assert REAL_PROGRAM_PATH("missing") is None


def test_a_process_start_time_is_read_from_its_elapsed_time() -> None:
    assert process.start_time(41, run=lambda args: "  01:05\n", now=NOW) == NOW - 65
    assert process.start_time(41, run=lambda args: "", now=NOW) is None  # gone
    assert process.start_time(41, run=lambda args: "soon", now=NOW) is None


def test_a_session_says_when_it_started_a_little_after_its_process() -> None:
    assert process.same_start(NOW, NOW - 30)
    assert process.same_start(NOW, NOW + 2)  # clocks read to the second
    assert not process.same_start(NOW, NOW + 3600)  # a later process has its pid
    assert not process.same_start(NOW, NOW - 3600)


def test_a_start_time_days_ago_is_read() -> None:
    assert process.start_time(41, run=lambda args: "2-03:04:05\n", now=NOW) == NOW - (
        2 * 86400 + 3 * 3600 + 4 * 60 + 5
    )


PS_TREE = "  1   0\n 10   1\n 20  10\n 30  20\n 31  20\n"


def test_a_process_s_ancestors_nearest_first() -> None:
    def run(args: Sequence[str]) -> str:
        return PS_TREE

    assert process.ancestors(30, run=run) == [20, 10]
    assert process.ancestors(10, run=run) == []
    assert process.ancestors(0, run=run) == []
    assert process.descends_from(30, 10, run=run)
    assert process.descends_from(30, 30, run=run)
    assert not process.descends_from(30, 31, run=run)


@pytest.mark.parametrize(("out", "front"), [(" 30 30\n", True), (" 30 41\n", False), ("", False)])
def test_in_foreground_when_its_group_has_the_terminal(out: str, front: bool) -> None:
    asked: list[Sequence[str]] = []

    def run(args: Sequence[str]) -> str:
        asked.append(args)
        return out

    assert process.in_foreground(30, run=run) is front
    assert asked == [["ps", "-o", "pgid=,tpgid=", "-p", "30"]]
    assert not process.in_foreground(0, run=run)
