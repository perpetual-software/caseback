from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from caseback import restore
from caseback.restore import Kept, Saved
from caseback.ui import live
from test_live import FakeTmux, make_view

from conftest import NOW

A = Kept("claude", "11111111-1111-1111-1111-111111111111", "/w/a", "Fix the build", in_tmux=True)
B = Kept("codex", "22222222-2222-2222-2222-222222222222", "/w/b", "Tidy", in_tmux=False)


def test_a_reboot_since_they_were_seen_loses_every_session_not_running() -> None:
    saved = Saved(NOW - 600, (A, B))
    after = restore.lost(saved, set(), now=NOW, booted=NOW - 60, tmux_started=NOW - 30)
    assert after.lost == (A, B)
    assert after.lost_at == NOW


def test_a_tmux_restart_loses_only_the_sessions_in_tmux() -> None:
    saved = Saved(NOW - 600, (A, B))
    after = restore.lost(saved, set(), now=NOW, booted=NOW - 9000, tmux_started=NOW - 30)
    assert after.lost == (A,)
    gone = restore.lost(saved, set(), now=NOW, booted=NOW - 9000, tmux_started=None)
    assert gone.lost == (A,)  # no tmux server at all


def test_sessions_closed_with_the_machine_and_tmux_carrying_on_are_not_lost() -> None:
    saved = Saved(NOW - 600, (A, B))
    after = restore.lost(saved, set(), now=NOW, booted=NOW - 9000, tmux_started=NOW - 8000)
    assert after.lost == ()


def test_sessions_running_again_are_not_lost() -> None:
    saved = Saved(NOW - 600, (A, B))
    after = restore.lost(saved, {A.key}, now=NOW, booted=NOW - 60, tmux_started=NOW - 30)
    assert after.lost == (B,)


def test_lost_sessions_are_offered_for_three_days() -> None:
    saved = Saved(NOW - 600, (), lost=(A,), lost_at=NOW - 3600)
    kept = restore.lost(saved, set(), now=NOW, booted=NOW - 9000, tmux_started=NOW - 8000)
    assert kept.lost == (A,)
    late = NOW + restore.KEEP_LOST_SECONDS
    dropped = restore.lost(saved, set(), now=late, booted=NOW - 9000, tmux_started=NOW - 8000)
    assert dropped.lost == ()


def test_the_file_round_trips_and_odd_entries_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "live" / "running.json"
    restore.save(path, Saved(NOW, (A, B), (B,), NOW - 5))
    assert restore.load(path) == Saved(NOW, (A, B), (B,), NOW - 5)
    path.write_text(json.dumps({
        "saved_at": "soon", "running": [{"agent": "x"}, 7, {**vars(A), "cwd": ""}],
        "lost": [{**vars(B), "title": 3}],
    }))  # fmt: skip
    assert restore.load(path) == Saved()
    path.write_text("[")
    assert restore.load(path) == Saved()
    assert restore.load(None) == Saved()


def test_the_boot_time_is_in_the_past() -> None:
    assert 0 < restore.booted_at() < NOW * 2


def reopening_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[live.LiveView, FakeTmux]:
    """A view started after a reboot, with one session seen running before it."""
    folder = tmp_path / "proj"
    folder.mkdir()
    running = tmp_path / "running.json"
    seen = Kept("claude", "33333333-3333-3333-3333-333333333333", str(folder), "Ship", True)
    restore.save(running, Saved(NOW - 900, (seen,)))
    monkeypatch.setattr(restore, "booted_at", lambda: NOW - 300)
    tmux = FakeTmux({})
    view = make_view()
    view.tmux, view.running_file, view.saved = tmux, running, restore.load(running)
    view.restart = lambda s: (["true", "--resume", s.session_id], ())
    view.reopen = lambda k: (["true", "--resume", k.session_id], ())
    return view, tmux


def test_after_a_reboot_u_reopens_the_lost_sessions_in_windows_of_their_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    view, tmux = reopening_view(tmp_path, monkeypatch)
    view.refresh(NOW)
    assert [k.title for k in view.saved.lost] == ["Ship"]
    view.draw(0)
    assert "↺ 1 session ended by a restart: u reopens" in capsys.readouterr().out
    # what runs now is kept for next time
    kept = json.loads((tmp_path / "running.json").read_text())
    assert {k["session_id"] for k in kept["running"]} == {
        s.session_id for s in view.sessions if s.alive and s.session_id
    }
    frame, page = view.draw(0)
    view.handle("u", frame, page)
    [made] = [c for c in tmux.calls if c[0] in ("new-window", "new-session") and "-d" in c]
    assert made[made.index("-c") + 1] == str(tmp_path / "proj")
    assert "33333333-3333-3333-3333-333333333333" in made[-1]
    assert view.saved.lost == ()
    assert json.loads((tmp_path / "running.json").read_text())["lost"] == []


def test_u_keeps_sessions_that_fail_to_reopen_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view, tmux = reopening_view(tmp_path, monkeypatch)
    view.refresh(NOW)
    [kept] = view.saved.lost
    launch = tmux.start_hidden
    monkeypatch.setattr(tmux, "start_hidden", lambda *_args, **_kwargs: False)
    view.reopen_lost()

    assert view.flash == "reopened 0 sessions; couldn't reopen 1"
    assert restore.load(tmp_path / "running.json").lost == (kept,)

    monkeypatch.setattr(tmux, "start_hidden", launch)
    view.reopen_lost()
    assert view.flash == "reopened 1 session"
    assert restore.load(tmp_path / "running.json").lost == ()


def test_u_with_nothing_lost_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    view, tmux = reopening_view(tmp_path, monkeypatch)
    monkeypatch.setattr(restore, "booted_at", lambda: NOW - 99_999)
    tmux.run = lambda args: str(NOW - 99_999) if args[0] == "display-message" else ""
    view.refresh(NOW)
    assert view.saved.lost == ()
    frame, page = view.draw(0)
    view.handle("u", frame, page)
    assert view.flash == "no sessions to reopen"


def test_sessions_an_app_started_arent_kept_to_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view, _ = reopening_view(tmp_path, monkeypatch)
    view.refresh(NOW)
    kept = {k.session_id for k in view.saved.running}
    desktop = next(s for s in view.sessions if s.session_id in kept)
    changed = [
        replace(s, entrypoint="claude-desktop") if s is desktop else s for s in view.sessions
    ]
    view.snapshot = replace(view.snapshot, sessions=changed)
    view.keep_running(NOW + restore.SAVE_EVERY_SECONDS)
    assert desktop.session_id not in {k.session_id for k in view.saved.running}


def test_nothing_is_saved_from_a_snapshot_an_agent_couldnt_be_read_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view, _ = reopening_view(tmp_path, monkeypatch)
    view.refresh(NOW)
    before = view.saved
    view.snapshot = replace(view.snapshot, sessions=[], problems={"Claude Code": "broke"})
    view.keep_running(NOW + restore.SAVE_EVERY_SECONDS)
    assert view.saved == before
