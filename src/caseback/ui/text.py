"""Terminal text: display width, safe text, styled segments and number formats.

Everything that ends up on screen goes through `fit`, which measures in
terminal cells rather than characters. That keeps boxes aligned when a prompt
contains CJK text or wide emoji.
"""

from __future__ import annotations

import re
import unicodedata

Seg = tuple[str, str]  # (text, SGR parameters such as "1;38;5;214"; "" for plain)

_ZERO_WIDTH = frozenset("\u200b\u200c\u200d\u2060\ufeff")  # zero-width spaces and joiners
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def char_width(ch: str) -> int:
    if ch in _ZERO_WIDTH or unicodedata.combining(ch) or "\ufe00" <= ch <= "\ufe0f":
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def width(text: str) -> int:
    """Terminal cells `text` takes up, ignoring ANSI escape sequences."""
    return sum(char_width(ch) for ch in _ANSI.sub("", text))


def clean(text: object) -> str:
    """One line of safe text: whitespace collapsed, control characters removed.

    Transcripts hold text from tools and the web. Stripping control characters
    stops an escape sequence in there from reaching the terminal.
    """
    return _CONTROL.sub("", " ".join(str(text).split()))


def truncate(text: str, cells: int) -> str:
    """`text` cut to at most `cells` terminal cells, ending in … if cut."""
    if cells <= 0:
        return ""
    if width(text) <= cells:
        return text
    out, used = [], 0
    for ch in text:
        w = char_width(ch)
        if used + w > cells - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


class Painter:
    """Turns segments into terminal output, with or without colour."""

    def __init__(self, color: bool = True, truecolor: bool = False) -> None:
        self.color = color
        self.truecolor = truecolor

    def paint(self, text: str, sgr: str) -> str:
        """`text` in the given style. Control characters in `text` are always removed,
        so no field drawn on screen can carry its own escape sequence."""
        text = _CONTROL.sub("", text)
        if not self.color or not sgr or not text:
            return text
        return f"\x1b[{sgr}m{text}\x1b[0m"

    def fit(self, segs: list[Seg], cells: int, flex: int | None = None) -> str:
        """Segments joined, cut with … and padded, so the result is exactly `cells` wide.

        By default whatever runs past the edge is cut. With `flex`, that segment
        is shortened first, so the segments after it (an age, a count) stay whole.
        """
        segs = [(_CONTROL.sub("", text), sgr) for text, sgr in segs]
        if flex is not None:
            over = sum(width(text) for text, _ in segs) - cells
            if over > 0:
                text, sgr = segs[flex]
                segs = [
                    *segs[:flex],
                    (truncate(text, max(width(text) - over, 1)), sgr),
                    *segs[flex + 1 :],
                ]
        out, used = [], 0
        for text, sgr in segs:
            room = cells - used
            if room <= 0:
                break
            if not text:
                continue
            piece = truncate(text, room)
            out.append(self.paint(piece, sgr))
            used += width(piece)
        return "".join(out) + " " * max(cells - used, 0)

    def join(self, segs: list[Seg]) -> str:
        return "".join(self.paint(text, sgr) for text, sgr in segs)


# ── number and path formats ─────────────────────────────────────────────────
def duration(seconds: float) -> str:
    """45s, 3m07s, 2h05m, 3d4h."""
    if not (0 < seconds < float("inf")):  # NaN, too, from a file
        return "-"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600}h"


def tokens(n: float) -> str:
    """950, 12k, 3.4M, 1.2B."""
    if n >= 1e9:
        return f"{n / 1e9:.1f}B"
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e3:
        return f"{n / 1e3:.0f}k"
    return str(int(n))


def size(n: float) -> str:
    """Bytes for people: 640 MB, 1.3 GB (powers of 1024, as Activity Monitor and top)."""
    if n >= 1024**3:
        return f"{n / 1024**3:.1f} GB"
    if n >= 1024**2:
        return f"{n / 1024**2:.0f} MB"
    return f"{n / 1024:.0f} KB"


def short_home(path: str, home: str) -> str:
    """`/home/ana/src/app` -> `~/src/app`."""
    if home and (path == home or path.startswith(home.rstrip("/") + "/")):
        return "~" + path[len(home.rstrip("/")) :]
    return path


def short_file(path: str, cwd: str, home: str) -> str:
    """A path relative to the session folder, squeezed to `first/…/name`."""
    prefix = cwd.rstrip("/") + "/"
    rel = path[len(prefix) :] if cwd and path.startswith(prefix) else short_home(path, home)
    parts = rel.split("/")
    return f"{parts[0]}/…/{parts[-1]}" if len(parts) > 2 else rel
