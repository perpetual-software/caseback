"""Terminal QR for the short, ASCII-only Remote link. No third-party services.

Version 5-L fits 106 ASCII bytes and takes 23 terminal lines with its border.
One block, byte mode, mask 0. The random token varies the data on each run.
"""

from __future__ import annotations

from itertools import cycle, islice

_SIZE = 37
WIDTH = _SIZE + 8
_DATA = 108
_PARITY = 26
CAPACITY = _DATA - 2


def _multiply(a: int, b: int) -> int:
    """Polynomial multiplication in the QR code's GF(256)."""
    result = 0
    while b:
        if b & 1:
            result ^= a
        b >>= 1
        a = (a << 1) ^ (0x11D if a & 128 else 0)
    return result


def _codewords(url: str) -> bytes:
    raw = url.encode("ascii")
    if len(raw) > CAPACITY:
        raise ValueError("Remote link is too long for the terminal QR code")
    # 4-bit byte mode, 8-bit length, payload, 4-bit terminator.
    data = bytearray.fromhex(f"4{len(raw):02x}{raw.hex()}0")
    data.extend(islice(cycle((0xEC, 0x11)), _DATA - len(data)))

    # Reed-Solomon generator with consecutive powers of two as roots.
    generator = [1]
    root = 1
    for _ in range(_PARITY):
        generator.append(0)
        for j in range(len(generator) - 1, 0, -1):
            generator[j] ^= _multiply(generator[j - 1], root)
        root = _multiply(root, 2)
    work = data + bytearray(_PARITY)
    for i in range(_DATA):
        factor = work[i]
        for j, coefficient in enumerate(generator):
            work[i + j] ^= _multiply(factor, coefficient)
    return bytes(data + work[_DATA:])


def matrix(url: str) -> list[list[bool]]:
    """Build the symbol, excluding the four-module white border."""
    grid: list[list[bool | None]] = [[None] * _SIZE for _ in range(_SIZE)]
    for i in range(_SIZE):
        grid[6][i] = grid[i][6] = i % 2 == 0
    for cx, cy in ((3, 3), (33, 3), (3, 33), (30, 30)):
        alignment = cx == 30
        radius = 2 if alignment else 4
        for y in range(max(0, cy - radius), min(_SIZE, cy + radius + 1)):
            for x in range(max(0, cx - radius), min(_SIZE, cx + radius + 1)):
                distance = max(abs(x - cx), abs(y - cy))
                grid[y][x] = distance != 1 if alignment else distance in (0, 1, 3)

    # Two copies of the L/0 format string, least significant bit first.
    for i, bit in enumerate(reversed("111011111000100")):
        if i < 8:
            grid[i + (i >= 6)][8] = grid[8][36 - i] = bit == "1"
        else:
            grid[8][14 - i + (i == 8)] = grid[22 + i][8] = bit == "1"
    grid[29][8] = True

    bits = iter(bit for word in _codewords(url) for bit in f"{word:08b}")
    # Fill pairs of columns alternately upwards and downwards, skipping timing.
    for pair, right in enumerate(range(36, 0, -2)):
        col = right - (right <= 6)
        for step in range(_SIZE):
            y = step if pair % 2 else 36 - step
            for x in (col, col - 1):
                if grid[y][x] is None:
                    grid[y][x] = (next(bits, "0") == "1") ^ ((x + y) % 2 == 0)
    return [[bool(cell) for cell in row] for row in grid]


# Pure black and white in the 256-color palette (ANSI 30/107 can be remapped to low-contrast greys).
_WHITE_BG = "\033[48;5;231m"
_BLACK_BG = "\033[48;5;16m"
_TOP_BLACK = "\033[38;5;231;48;5;16m"
_BOT_BLACK = "\033[38;5;16;48;5;231m"
_CELLS: tuple[tuple[str, str], ...] = (
    (_WHITE_BG, " "),  # top white, bottom white
    (_TOP_BLACK, "▄"),  # top black, bottom white (black bg fills top line-spacing gap)
    (_BOT_BLACK, "▄"),  # top white, bottom black
    (_BLACK_BG, " "),  # top black, bottom black (solid bg: no horizontal white cracks)
)


def terminal(url: str) -> str:
    """Two modules per character, using background-matched cells to survive line spacing."""
    blank = [False] * WIDTH
    rows = [blank] * 4 + [[False] * 4 + row + [False] * 4 for row in matrix(url)] + [blank] * 5
    lines = []
    for i in range(0, len(rows), 2):
        parts: list[str] = []
        current = ""
        for a, b in zip(rows[i], rows[i + 1], strict=True):
            style, glyph = _CELLS[a + 2 * b]
            if style != current:
                parts.append(style)
                current = style
            parts.append(glyph)
        parts.append("\033[0m")
        lines.append("".join(parts))
    return "\n".join(lines)
