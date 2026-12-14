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


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            '{"loggedIn":true,"subscriptionType":"team","planTier":"other","email":"private"}',
            "Team",
        ),
        ('{"loggedIn":true,"subscriptionType":"max"}', "Max"),
        ('{"loggedIn":false,"subscriptionType":"team"}', ""),
        ('{"loggedIn":true,"subscriptionType":"private"}', ""),
        ('{"loggedIn":true,"subscriptionType":{}}', ""),
        ("[]", ""),
        ("broken", ""),
    ],
)
def test_only_recognised_claude_plan_labels_survive(
    monkeypatch: pytest.MonkeyPatch, payload: str, expected: str
) -> None:
    import subprocess

    def status(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert command == ["claude", "auth", "status", "--json"]
        assert kwargs["timeout"] == 3
        return subprocess.CompletedProcess(command, 0, payload.encode())

    monkeypatch.setattr(subprocess, "run", status)
    assert limits.read_plan() == expected


def test_claude_plan_lookup_is_optional_and_cached(
    monkeypatch: pytest.MonkeyPatch, isolated_cache: Path
) -> None:
    from caseback.agents.base import AgentOptions
    from caseback.collect import gather
    from caseback.config import ProviderConfig, RoutingConfig

    calls = []

    def read_plan() -> str:
        calls.append(True)
        return "Team"

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(isolated_cache / "test-claude"))
    monkeypatch.setattr(limits, "read_plan", read_plan)
    agent = ClaudeCode()
    cfg = RoutingConfig()
    assert not gather([agent], NOW, routing=cfg).limits
    limits.save(limits.raw_windows(PAYLOAD), now=NOW)
    disabled = ClaudeCode(AgentOptions(usage_commands=False))
    assert gather([disabled], NOW, routing=cfg).limits[0].plan == ""
    manual = RoutingConfig(providers={"claude": ProviderConfig(plan="Team Premium")})
    assert gather([agent], NOW, routing=manual).limits[0].plan == "Team Premium"
    assert not calls
    assert gather([agent], NOW, routing=cfg).limits[0].plan == "Team"
    assert gather([agent], NOW + 1, routing=cfg).limits[0].plan == "Team"
    assert calls == [True]


def test_claude_plan_timeout_is_nonfatal(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def timeout(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired("claude", 3)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert limits.read_plan() == ""


def test_live_plan_lookup_does_not_block_or_start_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    started, release = threading.Event(), threading.Event()
    calls = []

    def lookup() -> str:
        calls.append(True)
        started.set()
        release.wait(timeout=3)
        return "Team"

    monkeypatch.setattr(limits, "read_plan", lookup)
    reader = limits.PlanReader()
    try:
        assert reader.get(background=True) == ""
        assert started.wait(timeout=2)
        assert reader.get(background=True) == ""
    finally:
        release.set()
    assert reader._thread is not None
    reader._thread.join(timeout=2)
    assert reader.get(background=True) == "Team"
    assert calls == [True]
