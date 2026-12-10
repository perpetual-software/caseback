from __future__ import annotations

import io
import json
import os
import time
from pathlib import Path

from caseback.agents.base import AgentOptions
from caseback.agents.claude import ClaudeCode, statusline, windows

from conftest import NOW, FakeClaude

SID = "0f6c2d1e-7a3b-4c5d-9e8f-1a2b3c4d5e6f"


def payload(size: object = 1_000_000, session_id: object = SID) -> dict[str, object]:
    return {"session_id": session_id, "context_window": {"context_window_size": size}}


def test_the_status_line_saves_each_sessions_window(isolated_cache: Path) -> None:
    assert statusline.main([], io.StringIO(json.dumps(payload())), io.StringIO()) == 0
    assert windows.load(SID) == 1_000_000
    assert (isolated_cache / "caseback" / "claude" / "windows" / SID).read_text() == "1000000"
    windows.save(payload(200_000))  # /model to a smaller one
    assert windows.load(SID) == 200_000


def test_only_session_ids_name_files_and_only_sizes_are_kept(isolated_cache: Path) -> None:
    for bad in ("../../evil", "", None, 7, f"{SID}/x"):
        windows.save(payload(session_id=bad))
        assert windows.load(str(bad)) == 0
    for size in (0, -1, 12, True, "1000000", 10**12, None):
        windows.save(payload(size))
        assert windows.load(SID) == 0
    assert not (isolated_cache / "caseback" / "claude" / "windows").exists()
    windows.save({"session_id": SID})  # older Claude Code: no window in the payload
    assert windows.load(SID) == 0


def test_unchanged_sizes_are_not_rewritten_and_old_files_go(isolated_cache: Path) -> None:
    windows.save(payload())
    path = windows.folder() / SID
    os.utime(path, (NOW - 100, NOW - 100))
    windows.save(payload())
    assert path.stat().st_mtime == NOW - 100  # the status line runs after every reply

    old = windows.folder() / "11111111-2222-3333-4444-555555555555"
    old.write_text("200000")
    os.utime(old, (time.time() - windows.KEEP_SECONDS - 60,) * 2)
    mine = windows.folder() / "notes.txt"  # not ours: never removed
    mine.write_text("x")
    os.utime(mine, (0, 0))
    windows.save(payload(200_000))
    assert not old.exists()
    assert mine.exists()
    assert path.exists()


def test_a_card_uses_the_window_claude_code_reported(
    fake_claude: FakeClaude, isolated_cache: Path
) -> None:
    fake_claude.session(101, SID, "/work/app", status="busy")
    fake_claude.transcript("/work/app", SID, [{"type": "ai-title", "aiTitle": "Ship it"}])
    agent = ClaudeCode(AgentOptions(), root=fake_claude.root, is_alive=fake_claude.is_alive)
    [s] = agent.sessions(NOW)
    assert s.activity is not None
    assert s.activity.context_window == 0  # not told: the card guesses
    windows.save(payload())
    [s] = agent.sessions(NOW)
    assert s.activity is not None
    assert s.activity.context_window == 1_000_000


def reading(used: int, percent: float, size: int = 1_000_000) -> dict[str, object]:
    """A status-line payload part way through a session (2.1.336+: percent of where it
    compacts)."""
    return {
        "session_id": SID,
        "context_window": {
            "context_window_size": size,
            "total_input_tokens": used,
            "used_percentage": percent,
        },
    }


def test_where_a_session_compacts_is_worked_out_once_it_can_be(isolated_cache: Path) -> None:
    windows.save(reading(40_000, 10))  # 10%: a whole percent leaves it 5% either way
    assert windows.compacts_at(SID) == 0
    windows.save(reading(148_000, 37))  # 400k, as Claude Code compacts a 1M model
    assert (windows.load(SID), windows.compacts_at(SID)) == (1_000_000, 400_000)
    windows.save(reading(30_000, 8))  # after compacting: too little to tell, kept
    assert windows.compacts_at(SID) == 400_000
    windows.save(reading(250_000, 25))  # auto-compact turned off: 250k is 25% of 1M
    assert windows.compacts_at(SID) == 0  # compacts at the window: measured against it
    windows.save(reading(150_000, 30))  # /autocompact 500k
    assert windows.compacts_at(SID) == 500_000
    windows.save(reading(98_000, 49, size=200_000))  # /model to a 200k one: at its window
    assert (windows.load(SID), windows.compacts_at(SID)) == (200_000, 0)


def test_the_closest_estimate_is_kept(isolated_cache: Path) -> None:
    windows.save(reading(80_000, 21))  # 381k, rounded to 380k
    assert windows.compacts_at(SID) == 380_000
    windows.save(reading(300_000, 75))  # fuller, so closer: 400k
    assert windows.compacts_at(SID) == 400_000
    windows.save(reading(84_000, 21))  # emptier again (400k, roughly): not taken
    assert windows.compacts_at(SID) == 400_000


def test_older_files_and_odd_readings(isolated_cache: Path) -> None:
    windows.folder().mkdir(parents=True)
    (windows.folder() / SID).write_text("1000000")  # saved by caseback 0.6
    assert (windows.load(SID), windows.compacts_at(SID)) == (1_000_000, 0)
    for used, percent in ((-5, 40), (100_000, 0), (100_000, 140), (100_000, True)):
        windows.save(reading(used, percent))
        assert windows.compacts_at(SID) == 0
    (windows.folder() / SID).write_text("1000000 2000000 50")  # past the window: ignored
    assert windows.compacts_at(SID) == 0


def test_a_card_measures_context_against_where_it_compacts(
    fake_claude: FakeClaude, isolated_cache: Path
) -> None:
    from caseback.ui.view import window_for

    fake_claude.session(101, SID, "/work/app", status="busy")
    fake_claude.transcript("/work/app", SID, [{"type": "ai-title", "aiTitle": "Ship it"}])
    agent = ClaudeCode(AgentOptions(), root=fake_claude.root, is_alive=fake_claude.is_alive)
    windows.save(reading(148_000, 37))
    [s] = agent.sessions(NOW)
    assert s.activity is not None
    assert (s.activity.context_window, s.activity.compacts_at) == (1_000_000, 400_000)
    assert window_for(s.activity, 0) == 400_000  # as Claude Code's own /context
    assert window_for(s.activity, 2_000_000) == 2_000_000  # --window still decides
