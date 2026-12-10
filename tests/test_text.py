from __future__ import annotations

import pytest

from caseback.ui.text import (
    Painter,
    clean,
    duration,
    short_file,
    short_home,
    tokens,
    truncate,
    width,
)


@pytest.mark.parametrize(
    ("text", "cells"),
    [
        ("hello", 5),
        ("日本語", 6),  # wide CJK
        ("🚀 go", 5),  # wide emoji
        ("é", 1),  # e + combining accent
        ("a\u200bb", 2),  # zero-width space
        ("\x1b[1;31mred\x1b[0m", 3),  # escape sequences take no room
    ],
)
def test_width_counts_terminal_cells(text: str, cells: int) -> None:
    assert width(text) == cells


def test_truncate_never_splits_a_wide_character() -> None:
    assert truncate("日本語テキスト", 6) == "日本…"
    assert width(truncate("日本語テキスト", 6)) <= 6
    assert truncate("short", 10) == "short"
    assert truncate("anything", 0) == ""


def test_clean_strips_control_characters_and_folds_whitespace() -> None:
    assert clean("a\n\tb   c") == "a b c"
    assert clean("before\x1b]0;pwned\x07after") == "before]0;pwnedafter"
    assert "\x1b" not in clean("\x1b[2J\x1b[Hcleared")


@pytest.mark.parametrize("cells", [1, 5, 12, 40])
@pytest.mark.parametrize("color", [True, False])
def test_fit_is_always_exactly_the_width_asked_for(cells: int, color: bool) -> None:
    p = Painter(color=color)
    segs = [("❯ ", "1"), ("修复登录错误 and more words", "38;5;252"), ("  3m ago", "2")]
    assert width(p.fit(segs, cells)) == cells
    assert width(p.fit(segs, cells, flex=1)) == cells


def test_fit_with_flex_keeps_the_trailing_segment_whole() -> None:
    p = Painter(color=False)
    out = p.fit([("> ", ""), ("a very long prompt indeed", ""), ("  5m ago", "")], 20)
    assert out == "> a very long promp…"
    out = p.fit([("> ", ""), ("a very long prompt indeed", ""), ("  5m ago", "")], 20, flex=1)
    assert out == "> a very lo…  5m ago"


def test_painter_without_colour_emits_no_escapes() -> None:
    assert Painter(color=False).join([("a", "1"), ("b", "31")]) == "ab"
    assert Painter(color=True).paint("a", "1") == "\x1b[1ma\x1b[0m"


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "-"), (45, "45s"), (187, "3m07s"), (7500, "2h05m"), (273_600, "3d4h")],
)
def test_duration(seconds: float, text: str) -> None:
    assert duration(seconds) == text


@pytest.mark.parametrize(
    ("n", "text"), [(950, "950"), (12_400, "12k"), (3_400_000, "3.4M"), (1.2e9, "1.2B")]
)
def test_tokens(n: float, text: str) -> None:
    assert tokens(n) == text


def test_paths() -> None:
    assert short_home("/home/ana/src/app", "/home/ana") == "~/src/app"
    assert short_home("/home/anabel/x", "/home/ana") == "/home/anabel/x"
    assert short_file("/w/app/src/deep/mod.py", "/w/app", "/home/ana") == "src/…/mod.py"
    assert short_file("/w/app/README.md", "/w/app", "/home/ana") == "README.md"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, 0.0])
def test_a_duration_that_isnt_one_is_a_dash(bad: float) -> None:
    from caseback.ui.text import duration

    assert duration(bad) == "-"
