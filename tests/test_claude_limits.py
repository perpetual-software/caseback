from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from caseback.agents.claude import ClaudeCode, limits, statusline

from conftest import NOW

PAYLOAD = {
    "model": {"display_name": "Opus 5.5"},
    "context_window": {"used_percentage": 38.4},
    "rate_limits": {
        "seven_day": {"used_percentage": 30, "resets_at": NOW + 3 * 86400},
        "five_hour": {"used_percentage": 12.2, "resets_at": NOW + 9660},
        "broken": {"used_percentage": "lots"},
    },
}


def test_windows_come_out_in_a_stable_order() -> None:
    windows = limits.windows(limits.raw_windows(PAYLOAD))
    assert [(w.label, w.used_percent) for w in windows] == [("5h", 12.2), ("week", 30.0)]


def test_save_and_load_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "limits.json"
    limits.save(limits.raw_windows(PAYLOAD), path, now=NOW)
    loaded = limits.load("claude", "Claude Code", path)
    assert loaded is not None
    assert (loaded.agent, loaded.captured_at) == ("claude", NOW)
    assert loaded.windows == limits.windows(limits.raw_windows(PAYLOAD))


def test_no_windows_keeps_the_last_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "limits.json"
    limits.save(limits.raw_windows(PAYLOAD), path, now=NOW)
    limits.save({}, path, now=NOW + 1)
    loaded = limits.load("claude", "Claude Code", path)
    assert loaded is not None
    assert loaded.captured_at == NOW


def test_load_tolerates_missing_and_bad_files(tmp_path: Path) -> None:
    assert limits.load("claude", "Claude Code", tmp_path / "missing.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("[]")
    assert limits.load("claude", "Claude Code", bad) is None


def test_statusline_saves_limits_and_prints_a_line(isolated_cache: Path) -> None:
    out = io.StringIO()
    assert statusline.main([], io.StringIO(json.dumps(PAYLOAD)), out) == 0
    text = out.getvalue()
    assert text.startswith("Opus 5.5")
    assert "ctx 38%" in text
    assert "5h" in text
    assert "week" in text
    saved = json.loads((isolated_cache / "caseback" / "claude" / "limits.json").read_text())
    assert set(saved["windows"]) == {"five_hour", "seven_day"}
    # and the adapter hands them to the dashboard
    shown = ClaudeCode(root=isolated_cache / "no-claude").usage_limits(NOW)
    assert shown is not None
    assert [w.label for w in shown.windows] == ["5h", "week"]


def test_statusline_never_fails_on_bad_input(isolated_cache: Path) -> None:
    out = io.StringIO()
    assert statusline.main([], io.StringIO("not json"), out) == 0
    assert out.getvalue() == "caseback\n"


def test_statusline_line_without_limits() -> None:
    assert statusline.line({"model": {"display_name": "Sonnet"}}, NOW) == "Sonnet"
    assert statusline.line({}, NOW) == "caseback"


def test_statusline_respects_no_color_and_sanitizes_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    dirty = {**PAYLOAD, "model": {"display_name": "Opus\x1b[31m 5.5\x07"}}
    out = statusline.line(dirty, NOW)
    assert "\x1b[" not in out
    assert "\x07" not in out
    assert out.startswith("Opus[31m 5.5 · ctx 38% · 5h 12%")
