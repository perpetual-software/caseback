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
