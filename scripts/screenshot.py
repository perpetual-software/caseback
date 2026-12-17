"""Render the README screenshot (docs/screenshot.svg) from the demo sessions.

The image is made from `caseback.demo`, never from a real screen, so it can't
leak anyone's prompts or paths. Run it after changing how cards look:

    uv run python scripts/screenshot.py
"""

from __future__ import annotations

import io
import sys
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

from rich.console import Console
from rich.terminal_theme import TerminalTheme
from rich.text import Text

from caseback.collect import gather
from caseback.demo import demo_agents
from caseback.model import Activity, Session, Status, Tokens
from caseback.ui.text import Painter
from caseback.ui.view import Context, TeamGroup, build

WIDTH = 116
OUT = Path(__file__).resolve().parent.parent / "docs" / "screenshot.svg"

# Perpetual's dark surface (#111827) with a standard ANSI palette.
THEME = TerminalTheme(
    (17, 24, 39),
    (209, 213, 219),
    [
        (17, 24, 39), (239, 83, 80), (102, 187, 106), (255, 202, 40),
        (99, 102, 241), (171, 71, 188), (38, 198, 218), (209, 213, 219),
    ],
    [
        (107, 114, 128), (255, 138, 128), (165, 214, 167), (255, 224, 130),
        (129, 140, 248), (206, 147, 216), (128, 222, 234), (255, 255, 255),
    ],
)  # fmt: skip


def team_screen(width: int, board: list[str] | None = None) -> list[str]:
    """Render a fictional team through the same dashboard as live sessions."""
    now = time.mktime((2026, 12, 8, 14, 32, 9, 0, 0, -1))
    home = "/home/dev"
    snap = gather(demo_agents(home=home, started=now), now)
    tasks = [
        (
            "lead",
            "Prevent duplicate refunds",
            "Coordinate the fix and review",
            "Checking team results",
            18000,
        ),
        (
            "code",
            "Make refund retries safe",
            "Add an idempotency check and tests",
            "All 12 refund tests pass.",
            32000,
        ),
        (
            "review",
            "Review the refund fix",
            "Check concurrent retries",
            "Reading tests/test_refunds.py",
            9000,
        ),
    ]
    members: list[Session] = []
    roles = {}
    for session, (role, title, prompt, action, output) in zip(snap.sessions, tasks, strict=False):
        lead = role == "lead"
        done = role == "code"
        status = Status.IDLE if done else Status.BUSY
        assert session.activity is not None
        activity = Activity(
            model=session.activity.model,
            git_branch="main" if lead else "fix/refunds",
            tokens=Tokens(output=output),
            tools=Counter({"Read": 12, "Bash": 3, "Edit": 5} if done else {"Read": 7, "Bash": 2}),
            files={"refunds.py": now - 80, "tests/test_refunds.py": now - 60} if done else {},
            last_turn_end=now - 30 if done else 0,
            last_prompt=prompt,
            last_prompt_at=now - 120,
            last_action="" if done else action,
            last_response=action if done else "",
            last_response_at=now - 30 if done else 0,
            last_written=now - (30 if done else 2),
        )
        members.append(
            replace(
                session,
                title=title,
                cwd=home + ("/src/ledger" if lead else "/src/ledger-refunds"),
                status=status,
                raw_status=status.value,
                waiting_for=None,
                activity=activity,
                read_only=role == "review",
                started_at=now - (600 - 180 * len(members)),
                status_since=now - (30 if done else 90),
            )
        )
        roles[session.key] = role
    team = "a" * 32
    snap = replace(snap, sessions=members)
    ctx = Context(
        session_teams=dict.fromkeys(roles, team),
        team_groups={team: TeamGroup(team, "ledger", members[0].key, roles=roles)},
        links={s.key: (members[0].key, roles[s.key]) for s in members[1:]},
        now=now,
        width=width,
        home=home,
        painter=Painter(color=True, truecolor=True),
        tick=3,
        selected=snap.sessions[1].key,
    )
    frame = build(snap, ctx)
    if board is not None:
        return [*frame.header, *board]
    caption = (
        " Teams · one Lead, a developer in a Git worktree and an independent read-only reviewer"
    )
    return [*frame.header, *frame.body, f"\x1b[38;5;117m{caption}\x1b[0m"]


def main() -> int:
    ansi = "\n".join(team_screen(WIDTH))

    console = Console(
        file=io.StringIO(), record=True, width=WIDTH, force_terminal=True, color_system="truecolor"
    )
    console.print(Text.from_ansi(ansi), crop=True, soft_wrap=False)
    OUT.parent.mkdir(exist_ok=True)
    console.save_svg(str(OUT), title="caseback · Teams", theme=THEME)
    print(f"wrote {OUT.relative_to(Path.cwd()) if OUT.is_relative_to(Path.cwd()) else OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
