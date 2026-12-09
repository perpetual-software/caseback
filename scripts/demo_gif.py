"""Record the README demo (docs/demo.gif) from the live view running on demo sessions.

Each frame is drawn by the real `LiveView`, fed scripted key presses, so the GIF
shows exactly what the tool does. Nothing touches real sessions. Needs Google
Chrome to turn frames into images (set CHROME to its path if it isn't the macOS
default):

    uv run python scripts/demo_gif.py
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from pathlib import Path

from PIL import Image
from rich.console import Console
from rich.text import Text

from caseback.collect import gather
from caseback.demo import demo_agents
from caseback.ui import live
from caseback.ui.live import LiveView
from caseback.ui.text import Painter

sys.path.insert(0, str(Path(__file__).parent))
from screenshot import THEME  # same colours as the static screenshot

COLS, ROWS = 100, 40
FRAME_MS = 220
OUT = Path(__file__).resolve().parent.parent / "docs" / "demo.gif"
CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
BATCH = 8  # frames per Chrome screenshot (a tall page, cut up afterwards)

# (key, caption shown in the footer, frames to hold). The docs session finishes
# 6 seconds into the demo, which the refresh at frame 24 picks up.
SCRIPT = [
    ("", "", 8),
    ("", "two sessions need you: the longest wait comes first", 12),
    ("", "", 4),
    ("", "a session just finished: it stays done until you look at it", 12),
    ("j", "j · next session", 4),
    ("j", "j · selecting it counts as looking, so it's just idle again", 12),
    (" ", "space · details: edited files and recent activity", 10),
    ("\x1b", "esc · close details", 4),
    ("g", "g · back to the session that has waited longest", 8),
]


class _Clock:
    """Recording time: one frame every FRAME_MS, however long rendering takes."""

    def __init__(self, start: float) -> None:
        self.now = start

    def time(self) -> float:
        return self.now


def frames() -> list[str]:
    now = time.time()
    clock = _Clock(now)
    live.time = clock  # type: ignore[assignment,attr-defined]  # the view reads this clock
    agents = demo_agents(home=str(Path.home()), started=now - 1)  # shown as ~/src/...
    view = LiveView(
        lambda t: gather(agents, t),
        Painter(color=True, truecolor=True),
        interval=1.0,
        bell=False,
        context_window=0,
    )
    shutil.get_terminal_size = lambda fallback=(0, 0): os.terminal_size((COLS + 1, ROWS))
    out, tick = [], 0
    view.refresh(now)
    with redirect_stdout(io.StringIO()):
        frame, page = view.draw(tick)  # establishes the selection
    for key, caption, hold in SCRIPT:
        if key:
            view.handle(key, frame, page)
        for i in range(hold):
            clock.now = now + tick * FRAME_MS / 1000
            if i % 4 == 0:
                view.refresh(clock.now)
            view.flash, view.flash_until = caption, (clock.now + 60 if caption else 0)
            buf = io.StringIO()
            with redirect_stdout(buf):
                frame, page = view.draw(tick)
            ansi = re.sub(r"\x1b\[(H|K|J)", "", buf.getvalue())
            out.append(ansi)
            tick += 1
    return out


def to_svg(ansi: str, path: Path) -> tuple[int, int]:
    console = Console(
        file=io.StringIO(),
        record=True,
        width=COLS + 1,
        force_terminal=True,
        color_system="truecolor",
    )
    console.print(Text.from_ansi(ansi), crop=True, soft_wrap=False)
    console.save_svg(str(path), title="caseback", theme=THEME)
    w, h = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"', path.read_text()).groups()  # type: ignore[union-attr]
    return round(float(w)), round(float(h))


def main() -> int:
    ansi_frames = frames()
    images: list[Image.Image] = []
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        size = (0, 0)
        svgs = []
        for i, ansi in enumerate(ansi_frames):
            svg = work / f"f{i:03}.svg"
            size = to_svg(ansi, svg)
            svgs.append(svg)
        w, h = size
        for start in range(0, len(svgs), BATCH):
            batch = svgs[start : start + BATCH]
            page = work / f"batch{start}.html"
            tags = "".join(f'<img src="{s.name}" width="{w}" height="{h}">' for s in batch)
            page.write_text(
                "<!doctype html><style>body{margin:0;background:#111827}"
                f"img{{display:block}}</style>{tags}"
            )
            png = work / f"batch{start}.png"
            subprocess.run(
                [CHROME, "--headless", "--disable-gpu", "--hide-scrollbars",
                 "--force-device-scale-factor=1", f"--user-data-dir={work / 'profile'}",
                 f"--window-size={w},{h * len(batch)}", "--allow-file-access-from-files",
                 f"--screenshot={png}", f"file://{page}"],
                check=True, capture_output=True,
            )  # fmt: skip
            with Image.open(png) as tall:
                for j in range(len(batch)):
                    images.append(tall.crop((0, j * h, w, (j + 1) * h)).convert("RGB"))

    palette = images[0].quantize(colors=255, method=Image.Quantize.MEDIANCUT)
    gif = [im.quantize(palette=palette, dither=Image.Dither.NONE) for im in images]
    gif[0].save(OUT, save_all=True, append_images=gif[1:], duration=FRAME_MS, loop=0, optimize=True)
    print(f"wrote {OUT.name}: {len(gif)} frames, {OUT.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
