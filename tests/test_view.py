from __future__ import annotations

import re
from datetime import UTC

import pytest

from caseback import __version__, demo
from caseback.model import Event, LimitWindow, Session, Snapshot, Status, UsageLimits
from caseback.ui.text import Painter, width
from caseback.ui.view import Context, build, render

from conftest import NOW, SnapshotCheck

HOME = "/home/dev"


def context(cells: int = 100, *, color: bool = False, **kwargs: object) -> Context:
    return Context(
        now=NOW,
        width=cells,
        home=HOME,
        painter=Painter(color=color),
        tz=UTC,
        **kwargs,  # type: ignore[arg-type]
    )


def snap(sessions: list[Session], limits: UsageLimits | None = None) -> Snapshot:
    return Snapshot(
        taken_at=NOW, sessions=sessions, limits=[limits] if limits else [], watching=["Claude Code"]
    )


def demo_sessions() -> list[Session]:
    return demo.sessions(NOW, HOME, started=NOW)


def test_demo_snapshot(snapshot: SnapshotCheck) -> None:
    text = render(snap(demo_sessions(), demo.plan_limits(NOW)), context(100))
    snapshot("demo-100.txt", text.replace(__version__, "<version>") + "\n")


@pytest.mark.parametrize("cells", [60, 80, 120, 200, 240])
@pytest.mark.parametrize("color", [True, False])
def test_every_line_fills_the_terminal_exactly(cells: int, color: bool) -> None:
    sessions = demo_sessions()
    assert sessions[0].activity is not None
    sessions[0].activity.last_prompt = "修复登录错误 🚀 " * 20  # wide characters
    sessions[1].title = "标题" * 40
    ctx = context(cells, color=color, expanded={s.key for s in sessions})
    frame = build(snap(sessions, demo.plan_limits(NOW)), ctx)
    for line in frame.header + frame.body:
        assert width(line) == cells, line


def test_two_columns_on_wide_terminals() -> None:
    sessions = demo_sessions()
    frame = build(snap(sessions, None), context(200))
    assert frame.spans[sessions[0].key][0] == frame.spans[sessions[1].key][0]
    narrow = build(snap(sessions, None), context(120))
    assert narrow.spans[sessions[1].key][0] > narrow.spans[sessions[0].key][1]


def test_selection_and_details() -> None:
    sessions = demo_sessions()
    key = sessions[0].key
    text = render(snap(sessions, None), context(100, selected=key, expanded={key}))
    assert "┏━" in text
    assert "recent" in text
    assert "session 5f0c2a7e-demo-0001" in text


def test_unknown_state_shows_what_the_agent_reported() -> None:
    [s, *_] = demo_sessions()
    s.status, s.raw_status = Status.OTHER, "shell"
    assert "? SHELL" in render(snap([s], None), context(100))


def test_empty() -> None:
    text = render(snap([], None), context(80))
    assert "no running sessions" in text
    nothing = render(Snapshot(taken_at=NOW), context(80))
    assert "no supported agents found" in nothing


def test_agents_are_named_only_when_several_are_on_screen() -> None:
    sessions = demo_sessions()
    assert "Claude Code (demo)  ~/src" not in render(snap(sessions), context(100))
    sessions[1].agent, sessions[1].agent_name = "other", "Other Agent"
    text = render(snap(sessions, demo.plan_limits(NOW)), context(100))
    assert "Other Agent  ~/src/storefront" in text
    assert "Claude Code (demo)  ~/src/payments-api" in text
    assert "◷ Claude Code (demo)" in text  # limits say whose they are


def test_problems_are_shown() -> None:
    s = Snapshot(taken_at=NOW, watching=["X"], problems={"X": "couldn't read sessions: boom"})
    assert "⚠ X: couldn't read sessions: boom" in render(s, context(100))


def test_no_field_can_inject_escape_sequences() -> None:
    """Every string a source supplies is drawn without its control characters."""
    evil = "x\x1b[2J\x1b]0;owned\x07\x9b31m"
    sessions = demo_sessions()
    for s in sessions:
        for name in ("session_id", "cwd", "raw_status", "name", "entrypoint", "version", "title"):
            setattr(s, name, evil)
        s.status = Status.OTHER
        a = s.activity
        if a is None:
            continue
        for name in ("model", "permission_mode", "git_branch", "last_prompt", "last_action",
                     "waiting_on", "recap"):  # fmt: skip
            setattr(a, name, evil)
        a.tools[evil] += 1
        a.files = {f"{evil}/{evil}.py": NOW}
        a.recent.append(Event(NOW, "tool", evil))
    for s in sessions[1:]:
        s.agent_name = evil  # several agents on screen, so names are drawn
    limits = UsageLimits("x", evil, NOW, (LimitWindow(evil, 10.0, NOW + 60),))
    hostile = Snapshot(
        taken_at=NOW, sessions=sessions, limits=[limits], watching=[evil], problems={evil: evil}
    )
    for color in (True, False):
        ctx = context(120, color=color, expanded={s.key for s in sessions})
        frame = build(hostile, ctx)
        for line in frame.header + frame.body:
            plain = re.sub(r"\x1b\[[0-9;]*m", "", line)  # our own colour codes
            assert not re.search(r"[\x00-\x1f\x7f-\x9f]", plain), repr(line)
            assert width(line) == 120
