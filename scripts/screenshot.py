"""Render the README screenshot (docs/screenshot.svg) from the demo sessions.

The image is made from `caseback.demo`, never from a real screen, so it can't
leak anyone's prompts or paths. Run it after changing how cards look:

    uv run python scripts/screenshot.py
"""

from __future__ import annotations

import io
import sys
import time
from pathlib import Path

from rich.console import Console
from rich.terminal_theme import TerminalTheme
from rich.text import Text

from caseback.collect import gather
from caseback.demo import demo_agents
from caseback.ui.text import Painter
from caseback.ui.view import Context, build

WIDTH = 104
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


def main() -> int:
    now = time.mktime((2026, 12, 8, 14, 32, 9, 0, 0, -1))
    home = "/home/dev"
    snap = gather(demo_agents(home=home, started=now), now)
    ctx = Context(
        now=now,
        width=WIDTH,
        home=home,
        painter=Painter(color=True, truecolor=True),
        tick=3,
        selected=snap.sessions[1].key,
    )
    frame = build(snap, ctx)
    help_line = " ↑↓ jk select   ⏎ details   o open folder   g/G top/bottom   q quit"
    ansi = "\n".join([*frame.header, *frame.body, f"\x1b[38;5;245m{help_line}\x1b[0m"])

    console = Console(
        file=io.StringIO(), record=True, width=WIDTH, force_terminal=True, color_system="truecolor"
    )
    console.print(Text.from_ansi(ansi), crop=True, soft_wrap=False)
    OUT.parent.mkdir(exist_ok=True)
    console.save_svg(str(OUT), title="caseback --demo", theme=THEME)
    print(f"wrote {OUT.relative_to(Path.cwd()) if OUT.is_relative_to(Path.cwd()) else OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
