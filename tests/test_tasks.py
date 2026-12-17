from __future__ import annotations

import json
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from caseback import cli, config, learning, tasks, teams
from caseback.model import Snapshot
from caseback.ui.live import LiveView
from caseback.ui.text import Painter, width
from caseback.ui.tmux import Tmux
from test_live import press
from test_route import StubAgent

from conftest import NOW

A = "a" * 32
B = "b" * 32
CFG = config.RoutingConfig(teams=config.TeamsConfig(enabled=True))


def add(path: Path, prompt: str, *after: int) -> tasks.Task:
    return tasks.add(path, prompt, role="explore", read_only=True, worktree=False, after=after)


def make_team(folder: Path, team_id: str = A) -> teams.TeamRecord:
    lead = teams.LeadRecord("", "%1", "tty1", 100, NOW, "claude:lead-1", "claude")
    return teams.create_team(
        project_cwd=str(folder), strategy="balanced", lead=lead, team_id=team_id
    )


def test_board_dependencies_are_project_local_private_and_acyclic(tmp_path: Path) -> None:
    path = tasks.board_path(str(tmp_path))
    assert not tasks.read(path)
    assert not path.exists()
    with pytest.raises(tasks.BoardError, match="empty"):
        add(path, "  ")
    first = add(path, "one")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    with pytest.raises(tasks.BoardError, match="unknown task"):
        add(path, "cycle", 2)
    second = add(path, "two")
    third = add(path, "three", second.id, first.id, first.id)
    assert third.after == third.blocked_by == [1, 2]
    assert not tasks.read(tasks.board_path(str(tmp_path / "other")))
    assert not learning.path().exists()
    with pytest.raises(tasks.BoardError, match="waiting"):
        tasks.claim(path, third, A, "explorer-3")
    tasks.claim(path, first, A, "explorer-1")
    tasks.finish(path, A, "explorer-1", done=True)
    tasks.claim(path, second, A, "explorer-2")
    tasks.finish(path, A, "explorer-2", done=False, reason="provider error")
    board = tasks.read(path)
    assert board[3].blocked_by == [2]
    assert board[2].state == "failed"
    tasks.claim(path, board[2], B, "explorer-1")
    tasks.finish(path, A, "explorer-2", done=True)  # stale result after a retry
    assert tasks.read(path)[2].state == "running"
    tasks.finish(path, B, "explorer-1", done=True)
    board = tasks.read(path)
    assert [a.state for a in board[2].attempts] == ["failed", "done"]
    assert board[3].state == "ready"


def test_simultaneous_claims_only_one_wins(tmp_path: Path) -> None:
    path = tasks.board_path(str(tmp_path))
    task = add(path, "find the bug")

    def claim(team_id: str) -> str:
        try:
            tasks.claim(path, task, team_id, "explorer-1")
        except tasks.BoardError as exc:
            return exc.code
        return "ok"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, (A, B))) == ["ok", "task_changed"]
    with pytest.raises(tasks.BoardError, match="running"):
        tasks.cancel(path, 1)
    assert len(tasks.read(path)[1].attempts) == 1


def test_cancel_does_not_unlock_dependents_or_reuse_ids(tmp_path: Path) -> None:
    path = tasks.board_path(str(tmp_path))
    add(path, "one")
    add(path, "two", 1)
    with pytest.raises(tasks.BoardError, match="dependent"):
        tasks.cancel(path, 1)
    tasks.cancel(path, 2)
    assert tasks.cancel(path, 1).state == "cancelled"
    with pytest.raises(tasks.BoardError, match="cancelled"):
        add(path, "three", 1)
    assert add(path, "three").id == 3


def test_new_lead_recovers_results_without_relaunch(tmp_path: Path) -> None:
    old = make_team(tmp_path)
    path = tasks.board_path(old.project_cwd)
    for n in range(1, 4):
        tasks.claim(path, add(path, str(n)), A, f"explorer-{n}")
    old.members = [
        teams.MemberRecord("explorer-1", "explore", "codex", status="done", final_reply="answer"),
        teams.MemberRecord("explorer-2", "explore", "codex", expires_at=1),
    ]
    teams._write_private_json(teams.state_path(A), old.to_dict())
    new = make_team(tmp_path, B)
    board = tasks.refresh(tasks.board_path(new.project_cwd), Snapshot(NOW), Tmux(run=lambda _: ""))
    assert [t.state for t in board.values()] == ["done", "failed", "failed"]
    assert "expired" in board[2].attempts[0].reason
    assert "missing" in board[3].attempts[0].reason
    assert new.members == []


def test_task_cli_disabled_and_offline_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    args = ["team", "task", "list", "--folder", str(tmp_path), "--json"]
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "teams_disabled"
    monkeypatch.setattr(config, "load_config", lambda: CFG)
    monkeypatch.setattr("caseback.cli.shutil.which", lambda _: None)
    path = tasks.board_path(str(tmp_path))
    add(path, "a\x1b[31m secret")
    assert cli.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert payload["tasks"][0]["state"] == "ready"
    assert cli.main(args[:-1]) == 0
    assert "\x1b" not in capsys.readouterr().out
    path.write_bytes(b"corrupt")
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "board_error"
    assert path.read_bytes() == b"corrupt"


@pytest.fixture
def lead(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> teams.TeamRecord:
    team = make_team(tmp_path)

    def run(args: list[str]) -> str:
        if args[0] in ("new-window", "new-session"):
            return "%7\t$1\t@7\t/dev/ttys007\t777"
        return ""

    monkeypatch.setattr(cli, "Tmux", lambda: Tmux(run=run))
    monkeypatch.setattr(config, "load_config", lambda: CFG)
    monkeypatch.setattr("caseback.cli.shutil.which", lambda x: "/bin/echo")
    monkeypatch.setattr(cli, "watched_agents", lambda *a: ([StubAgent("codex", "Codex CLI")], {}))
    monkeypatch.setattr(cli, "gather", lambda *a, **kw: Snapshot(NOW))
    monkeypatch.setattr(teams, "identify_caller", lambda *a, **kw: teams.CallerIdentity("pid"))
    monkeypatch.setattr(teams, "verify_lead", lambda *a: teams.LeadVerification(True, team=team))
    return team


def test_task_cli_plan_dependency_and_launch(
    lead: teams.TeamRecord, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def call(*args: str, code: int = 0) -> dict[str, Any]:
        assert cli.main(["team", "task", *args, "--json"]) == code
        return dict(json.loads(capsys.readouterr().out))

    task = call("add", "--role", "explore", "Question")["tasks"][0]
    assert task["id"] == 1
    assert task["read_only"]
    assert call("add", "--after", "1", "Write")["tasks"][0]["blocked_by"] == [1]
    assert call("run", "2", code=1)["error"] == "blocked"
    assert call("run", "1", "--dry-run")["task"]["attempts"] == []
    assert call("retry", "1", code=1)["error"] == "invalid_state"
    result = call("run", "1")
    assert result["status"] == "launched"
    assert result["member_id"] == "explorer-1"
    assert result["task"]["state"] == "running"
    monkeypatch.setattr(teams, "verify_lead", lambda *a: teams.LeadVerification(False))
    assert call("add", "bypass", code=1)["error"] == "unverified_caller"
    assert len(tasks.read(tasks.board_path(lead.project_cwd))) == 2


@pytest.mark.parametrize(("status", "tries"), [("provider", 2), ("timeout", 1), ("failed", 1)])
def test_automatic_retry_requires_provider_error(
    lead: teams.TeamRecord,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
    tries: int,
) -> None:
    path = tasks.board_path(lead.project_cwd)
    add(path, "Investigate")

    def wait(team_id: str, member_id: str, **kwargs: Any) -> teams.MemberResult:
        assert kwargs["wait"]
        record = teams.load_team(team_id)
        assert record is not None
        member = record.member(member_id)
        assert member is not None
        if status == "timeout":
            return teams.MemberResult(False, 124, team_id, member_id, status="timed_out")
        member.status = "failed"
        member.provider_error = status == "provider"
        teams._persist_member(team_id, member)
        return teams.MemberResult(False, 1, team_id, member_id, status="failed", reason=status)

    monkeypatch.setattr(teams, "member_result", wait)
    code = cli.main(["team", "task", "run", "1", "--wait", "--retries", "1", "--json"])
    assert code == (124 if status == "timeout" else 1)
    task = json.loads(capsys.readouterr().out)["task"]
    assert len(task["attempts"]) == tries
    assert task["state"] == ("running" if status == "timeout" else "failed")


def test_board_overlay_refresh_scroll_and_escape(tmp_path: Path) -> None:
    team = make_team(tmp_path)
    path = tasks.board_path(team.project_cwd)
    add(path, "Check \x1b[31m schema")
    add(path, "Prepare tests", 1)
    tmux = Tmux(run=lambda _: "")
    tmux.teams[team.lead.session_key] = A
    view = LiveView(
        lambda _: Snapshot(NOW),
        Painter(False),
        interval=1,
        bell=False,
        context_window=0,
        tmux=tmux,
        routing_config=CFG,
    )
    view.selected = team.lead.session_key
    assert press(view, "B")
    lines = view.board_lines(70, 4)
    assert "1 ready" in lines[0]
    assert "needs #1" in lines[2]
    assert all(width(line) <= 70 and "\x1b" not in line for line in lines)
    add(path, "Parallel task")
    assert press(view, "r")
    assert press(view, "j")
    assert "Parallel task" in view.board_lines(70, 3)[2]
    assert press(view, "\x1b")
    assert not view.board_folder


def test_approval_denial_cannot_be_retried_automatically(
    lead: teams.TeamRecord, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tasks.board_path(lead.project_cwd)
    add(path, "Investigate")
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True, approve_read_only=True))
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    monkeypatch.setattr(Tmux, "has_attached_dashboard", lambda _: True)

    def deny(*args: Any, **kw: Any) -> tuple[str, str]:
        assert tasks.read(path)[1].state == "running"
        return "approval_denied", "declined"

    monkeypatch.setattr(teams, "_await_approval", deny)
    for i, op in enumerate(("run", "retry"), 1):
        assert cli.main(["team", "task", op, "1", "--wait", "--retries", "3", "--json"]) == 1
        result = json.loads(capsys.readouterr().out)
        assert result["error"] == "approval_denied"
        assert result["task"]["state"] == "failed"
        assert len(result["task"]["attempts"]) == i
    record = teams.load_team(lead.team_id)
    assert record
    assert all(m.status == "cancelled" and not m.pane for m in record.members)


def test_show_recovers_previous_leads_reply_only_for_same_project(
    lead: teams.TeamRecord, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tasks.board_path(lead.project_cwd)
    tasks.claim(path, add(path, "Find bug"), B, "explorer-1")
    old = make_team(Path(lead.project_cwd), B)
    old.members.append(
        teams.MemberRecord(
            "explorer-1",
            "explore",
            "codex",
            status="done",
            final_reply="verified answer",
            worktree_path="/tmp/checkout",
            branch="test",
        )
    )
    teams._write_private_json(teams.state_path(B), old.to_dict())
    assert cli.main(["team", "task", "show", "1", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["handback"]["response"] == "verified answer"
    assert result["handback"]["branch"] == "test"
    assert b"verified answer" not in path.read_bytes()
    old.project_cwd = "/different"
    teams._write_private_json(teams.state_path(B), old.to_dict())
    assert tasks.handback(path, tasks.read(path)[1]) is None


def test_concurrent_board_change_releases_reservation_before_launch(
    lead: teams.TeamRecord, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tasks.board_path(lead.project_cwd)
    add(path, "Read file")
    claim = tasks.claim

    def race(path: Path, task: tasks.Task, team_id: str, member: str) -> None:
        tasks.cancel(path, task.id)
        claim(path, task, team_id, member)

    monkeypatch.setattr(tasks, "claim", race)
    assert cli.main(["team", "task", "run", "1", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "task_changed"
    record = teams.load_team(lead.team_id)
    assert record
    assert record.members[0].status == "cancelled"
    assert not record.members[0].pane
    assert not tasks.read(path)[1].attempts


def test_successful_wait_releases_dependent_task(
    lead: teams.TeamRecord, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tasks.board_path(lead.project_cwd)
    add(path, "Investigate")
    add(path, "Plan", 1)
    # Simulate an independently observed completion while the Lead was waiting.
    # The real team result reader must use that verified reply even after pane exit.
    activate = teams.activate_member

    def complete(*args: Any, **kw: Any) -> teams.MemberRecord:
        member = activate(*args, **kw)
        assert member is not None
        member.status = "done"
        member.final_reply = "The checkout is clean."
        teams._persist_member(lead.team_id, member)
        return member

    monkeypatch.setattr(teams, "activate_member", complete)
    assert cli.main(["team", "task", "run", "1", "--wait", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["task"]["state"] == "done"
    assert result["response"] == "The checkout is clean."
    assert tasks.read(path)[2].state == "ready"


def test_different_tmux_server_does_not_adopt_reused_pane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    team = make_team(tmp_path)
    path = tasks.board_path(team.project_cwd)
    tasks.claim(path, add(path, "test"), A, "explorer-1")
    team.lead.server = "old:1"
    team.members.append(
        teams.MemberRecord(
            "explorer-1", "explore", "codex", status="running", pane="%7", root_pid=123
        )
    )
    teams._write_private_json(teams.state_path(A), team.to_dict())
    tmux = Tmux(run=lambda args: "other\t123")
    monkeypatch.setattr(tasks, "pid_alive", lambda pid: True)
    assert tasks.refresh(path, Snapshot(NOW), tmux)[1].state == "running"
    monkeypatch.setattr(tasks, "pid_alive", lambda pid: False)
    assert tasks.refresh(path, Snapshot(NOW), tmux)[1].state == "failed"


def test_first_invalid_dependency_does_not_break_new_board(
    lead: teams.TeamRecord, capsys: pytest.CaptureFixture[str]
) -> None:
    command = ["team", "task", "add", "--json"]
    assert cli.main([*command, "--after", "1", "premature"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "unknown_task"
    assert cli.main(["team", "task", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"] == []
    assert cli.main([*command, "first real task"]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"][0]["id"] == 1


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE attempts SET member=NULL",
        "UPDATE attempts SET state='unexpected'",
        "UPDATE attempts SET started='bad timestamp'",
        "UPDATE tasks SET role=X'414243'",
        "UPDATE tasks SET read_only=42",
        "UPDATE tasks SET prompt=X'FF'",
        "UPDATE attempts SET reason=X'FF'",
    ],
)
def test_invalid_rows_report_a_structured_error_without_modifying_board(
    lead: teams.TeamRecord, capsys: pytest.CaptureFixture[str], mutation: str
) -> None:
    import sqlite3
    from contextlib import closing

    path = tasks.board_path(lead.project_cwd)
    tasks.claim(path, add(path, "test"), A, "explorer-1")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(mutation)
    saved = path.read_bytes()
    assert cli.main(["team", "task", "list", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_board"
    assert path.read_bytes() == saved
