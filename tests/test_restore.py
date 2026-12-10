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
    view.snapshot = replace(
        view.snapshot, sessions=[], problems={"Claude Code": "broke"}, unread=["claude"]
    )
    view.keep_running(NOW + restore.SAVE_EVERY_SECONDS)
    assert view.saved == before


def test_a_problem_that_isnt_reading_sessions_doesnt_stop_keeping_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # an agent that didn't load (`-a typo`), or limits it couldn't read: sessions still count
    view, _ = reopening_view(tmp_path, monkeypatch)
    view.refresh(NOW)
    view.snapshot = replace(view.snapshot, problems={"typo": "no such agent"})
    kept = {k.session_id for k in view.saved.running}
    gone = next(s for s in view.sessions if s.session_id in kept)
    view.snapshot = replace(view.snapshot, sessions=[s for s in view.sessions if s is not gone])
    view.keep_running(NOW + restore.SAVE_EVERY_SECONDS)
    assert gone.session_id not in {k.session_id for k in view.saved.running}


def test_long_shutdown_keeps_valid_recovery_candidates_and_loss_expiry_is_per_session() -> None:
    # powered off for 4 days (> KEEP_LOST_SECONDS): session seen before shutdown is still recovered
    four_days = 4 * 86400
    saved = Saved(NOW - four_days, (A,), running_at={A.key: NOW - four_days})
    recovered = restore.lost(saved, set(), now=NOW, booted=NOW - 60, tmux_started=NOW - 30)
    assert recovered.lost == (A,)
    assert recovered.lost_since == {A.key: NOW}

    # detecting a new loss for A does not extend B's nearly-expired recovery offer
    b_lost_at = NOW - restore.KEEP_LOST_SECONDS + 3600  # 1 hour left for B
    both = Saved(
        NOW - 600,
        (A,),
        lost=(B,),
        lost_at=b_lost_at,
        running_at={A.key: NOW - 600},
        lost_since={B.key: b_lost_at},
    )
    after_a_lost = restore.lost(both, set(), now=NOW, booted=NOW - 60, tmux_started=NOW - 30)
    assert after_a_lost.lost == (A, B)
    assert after_a_lost.lost_since == {A.key: NOW, B.key: b_lost_at}
    # 2 hours later: B has expired, A is still offered
    later = restore.lost(
        after_a_lost, set(), now=NOW + 7200, booted=NOW - 60, tmux_started=NOW - 30
    )
    assert later.lost == (A,)


def test_agent_filter_recovers_selected_agents_and_preserves_other_agents_in_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "proj"
    folder.mkdir()
    running = tmp_path / "running.json"
    claude = Kept("claude", "11111111-1111-1111-1111-111111111111", str(folder), "Ship", True)
    codex = Kept("codex", "22222222-2222-2222-2222-222222222222", str(folder), "Audit", False)

    # a Claude-only refresh preserves codex's original running_at instead of bumping it
    old_seen = NOW - 5000
    restore.save(running, Saved(old_seen, (claude, codex)))
    monkeypatch.setattr(restore, "booted_at", lambda: old_seen - 1000)
    tmux = FakeTmux({})
    tmux.run = lambda args: str(old_seen - 1000) if args[0] == "display-message" else ""
    view = make_view()
    view.tmux, view.running_file = tmux, running
    view.only_agents = frozenset({"claude"})
    view.saved = restore.load(running)
    view.restart = lambda s: (["true", "--resume", s.session_id], ())
    view.reopen = lambda k: (["true", "--resume", k.session_id], ())
    view.refresh(NOW - 600)
    on_disk = restore.load(running)
    assert codex in on_disk.running
    assert on_disk.running_at[codex.key] == old_seen

    # after a reboot, -a claude offers/reopens only claude and leaves codex untouched with its
    # original running_at for a full dashboard to recover
    restore.save(running, Saved(NOW - 900, (claude, codex)))
    monkeypatch.setattr(restore, "booted_at", lambda: NOW - 300)
    view2 = make_view()
    view2.tmux, view2.running_file = FakeTmux({}), running
    view2.only_agents = frozenset({"claude"})
    view2.saved = restore.load(running)
    view2.restart = lambda s: (["true", "--resume", s.session_id], ())
    view2.reopen = lambda k: (["true", "--resume", k.session_id], ())
    view2.refresh(NOW)
    assert "↺ 1 session ended by a restart: u reopens" in view2.footer(120, 0, 10)
    view2.reopen_lost()
    assert view2.flash == "reopened 1 session"
    assert "u reopens" not in view2.footer(120, 0, 10)
    after_u = restore.load(running)
    assert after_u.lost == ()
    assert codex in after_u.running
    assert after_u.running_at[codex.key] == NOW - 900

    # a full dashboard then detects codex as lost from its preserved running_at
    full = restore.lost(after_u, set(), now=NOW + 10, booted=NOW - 300, tmux_started=NOW - 300)
    assert [k.key for k in full.lost] == [codex.key]


def test_concurrent_filtered_dashboards_do_not_overwrite_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback.model import Session, Snapshot, Status

    folder = tmp_path / "proj"
    folder.mkdir()
    running = tmp_path / "running.json"
    monkeypatch.setattr(restore, "booted_at", lambda: NOW - 99_999)

    def make_scoped(agent: str, sid: str) -> live.LiveView:
        session = Session(agent, agent, sid, 123, str(folder), Status.IDLE, "idle", True, NOW, NOW)
        tmux = FakeTmux({})
        tmux.run = lambda args: str(NOW - 99_999) if args[0] == "display-message" else ""
        view = make_view()
        view.load = lambda now: Snapshot(now, sessions=[session])
        view.tmux, view.running_file = tmux, running
        view.only_agents = frozenset({agent})
        view.saved = restore.load(running)
        view.restart = lambda s: (["true", "--resume", s.session_id], ())
        view.reopen = lambda k: (["true", "--resume", k.session_id], ())
        return view

    # codex-only opens first (empty disk), then claude-only saves, then codex-only saves
    codex_view = make_scoped("codex", "22222222-2222-2222-2222-222222222222")
    claude_view = make_scoped("claude", "11111111-1111-1111-1111-111111111111")
    claude_view.refresh(NOW)
    codex_view.refresh(NOW + 5)
    saved = restore.load(running)
    assert {k.agent for k in saved.running} == {"claude", "codex"}
    assert saved.running_at["claude:11111111-1111-1111-1111-111111111111"] == NOW
    assert saved.running_at["codex:22222222-2222-2222-2222-222222222222"] == NOW + 5


def test_overlapping_filtered_dashboard_saves_serialize_and_keep_both_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from caseback.model import Session, Snapshot, Status

    folder = tmp_path / "proj"
    folder.mkdir()
    running = tmp_path / "running.json"
    monkeypatch.setattr(restore, "booted_at", lambda: NOW - 99_999)

    def make_scoped(agent: str, sid: str) -> live.LiveView:
        session = Session(agent, agent, sid, 123, str(folder), Status.IDLE, "idle", True, NOW, NOW)
        tmux = FakeTmux({})
        tmux.run = lambda args: str(NOW - 99_999) if args[0] == "display-message" else ""
        view = make_view()
        view.load = lambda now: Snapshot(now, sessions=[session])
        view.tmux, view.running_file = tmux, running
        view.only_agents = frozenset({agent})
        view.saved = restore.load(running)
        view.restart = lambda s: (["true", "--resume", s.session_id], ())
        view.reopen = lambda k: (["true", "--resume", k.session_id], ())
        return view

    claude_view = make_scoped("claude", "11111111-1111-1111-1111-111111111111")
    codex_view = make_scoped("codex", "22222222-2222-2222-2222-222222222222")

    real_load = restore.load
    first_in_load = threading.Event()
    release_first = threading.Event()
    second_entered_load = threading.Event()
    calls = 0

    def gated_load(path: Path | None) -> Saved:
        nonlocal calls
        calls += 1
        data = real_load(path)
        if calls == 1:
            first_in_load.set()
            assert release_first.wait(5)
        else:
            second_entered_load.set()
        return data

    monkeypatch.setattr(restore, "load", gated_load)
    t1 = threading.Thread(target=claude_view.refresh, args=(NOW,))
    t2 = threading.Thread(target=codex_view.refresh, args=(NOW + 5,))
    t1.start()
    assert first_in_load.wait(5)
    t2.start()
    # second dashboard must block on the lock until the first finishes its read-merge-write
    assert not second_entered_load.wait(0.1)
    release_first.set()
    t1.join(5)
    t2.join(5)
    assert second_entered_load.is_set()

    saved = real_load(running)
    assert {k.agent for k in saved.running} == {"claude", "codex"}
    assert saved.running_at["claude:11111111-1111-1111-1111-111111111111"] == NOW
    assert saved.running_at["codex:22222222-2222-2222-2222-222222222222"] == NOW + 5


def test_a_read_only_session_is_kept_read_only(tmp_path: Path) -> None:
    path = tmp_path / "running.json"
    locked = replace(B, read_only=True)
    restore.save(path, Saved(NOW, (A, locked)))
    assert restore.load(path).running == (A, locked)


@pytest.mark.parametrize(
    ("agent", "kept", "extra"),
    [
        ("claude", A, ["--permission-mode", "plan"]),
        ("codex", B, ["--sandbox=read-only"]),
        ("antigravity", replace(B, agent="antigravity"), ["--mode=plan"]),
    ],
)
def test_u_reopens_a_read_only_session_read_only(agent: str, kept: Kept, extra: list[str]) -> None:
    from caseback.agents.antigravity import AntigravityCLI
    from caseback.agents.claude import ClaudeCode
    from caseback.agents.codex import CodexCLI
    from caseback.cli import reopen_command

    adapter = {"claude": ClaudeCode, "codex": CodexCLI, "antigravity": AntigravityCLI}[agent]()
    plain = reopen_command(adapter, kept)
    assert plain is not None
    locked = reopen_command(adapter, replace(kept, read_only=True))
    assert locked is not None
    assert locked[0] == [*plain[0], *extra]


def test_u_wont_reopen_read_only_where_the_agent_cant_say_how() -> None:
    from caseback.agents.claude import ClaudeCode
    from caseback.cli import reopen_command

    class NoReadOnly(ClaudeCode):
        def read_only_args(self) -> list[str]:
            return []

    assert reopen_command(NoReadOnly(), A) is not None
    assert reopen_command(NoReadOnly(), replace(A, read_only=True)) is None


def test_sessions_running_read_only_are_kept_as_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback.model import Activity

    view, _ = reopening_view(tmp_path, monkeypatch)
    view.refresh(NOW)
    kept = [s for s in view.sessions if s.session_id in {k.session_id for k in view.saved.running}]
    assert len(kept) >= 2
    started, planning = kept[0], kept[1]
    changed = [
        replace(s, read_only=True)
        if s is started
        else replace(s, activity=replace(s.activity or Activity(), permission_mode="plan"))
        if s is planning
        else s
        for s in view.sessions
    ]
    view.snapshot = replace(view.snapshot, sessions=changed)
    view.keep_running(NOW + restore.SAVE_EVERY_SECONDS)
    read_only = {k.session_id for k in view.saved.running if k.read_only}
    assert read_only == {started.session_id, planning.session_id}
