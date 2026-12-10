from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from caseback import ask, events
from caseback.agents.base import MAX_PROMPT_BYTES, Agent, clean_prompt
from caseback.model import Activity, LimitWindow, Session, Snapshot, Status, UsageLimits, WaitReason
from caseback.ui.tmux import PARENT_OPTION, ROLE_OPTION, Tmux, shell_line

from conftest import NOW


class FakeAgent(Agent):
    chooses_model = True
    accepts_prompt = True
    supports_read_only = True

    def __init__(self, agent_id: str, name: str) -> None:
        super().__init__()
        self.id = agent_id
        self.name = name
        self.closed: list[str] = []

    def available(self) -> bool:
        return True

    def sessions(self, now: float) -> list[Session]:
        return []

    def start_command(self, cwd: str) -> list[str] | None:
        return [self.id]

    def start_with(
        self,
        cwd: str,
        *,
        model: str = "",
        name: str = "",
        prompt: str = "",
        read_only: bool = False,
    ) -> list[str] | None:
        cmd = [self.id]
        if model:
            cmd.append(f"--model={model}")
        if read_only:
            cmd.append("--read-only")
        cleaned = clean_prompt(prompt)
        if cleaned:
            cmd += ["--", cleaned]
        return cmd

    def close(self, session: Session) -> str | None:
        self.closed.append(session.key)
        return None


class RecordingTmux(Tmux):
    def __init__(
        self,
        *,
        tty_map: dict[int, str] | None = None,
        pane_pid: int = 500,
        alive: bool = True,
    ) -> None:
        self.calls: list[list[str]] = []
        self.pane_pid_value = pane_pid
        self._alive = alive
        self.tty_map = dict(tty_map or {})
        super().__init__(run=self._run, ttys=lambda pids: dict(self.tty_map), tty=None)

    def _run(self, args: list[str]) -> str | None:
        self.calls.append(args)
        if args[0] in ("new-window", "new-session"):
            return f"%9\t$1\t@9\t/dev/ttys009\t{self.pane_pid_value}\n"
        if args[0] == "display-message" and "#{pane_dead}\t#{pane_pid}" in args:
            return f"0\t{self.pane_pid_value}\n" if self._alive else "1\t0\n"
        if args[0] == "display-message" and "#{pane_dead}" in args:
            return "0\n" if self._alive else "1\n"
        if args[0] == "list-sessions":
            return "100\t$1\n"
        return ""


def _session(
    agent: str,
    status: Status,
    *,
    pid: int = 555,
    started_at: float = NOW,
    response: str = "",
    error: str = "",
    last_action: str = "",
    waiting_for: WaitReason | None = None,
) -> Session:
    return Session(
        agent,
        agent,
        "sid-9",
        pid,
        "/w",
        status,
        status.value,
        True,
        started_at,
        started_at,
        waiting_for=waiting_for,
        activity=Activity(last_response=response, last_error=error, last_action=last_action),
    )


def test_ask_dry_run_routes_without_launching(tmp_path: Path) -> None:
    claude, codex = FakeAgent("claude", "Claude Code"), FakeAgent("codex", "Codex CLI")
    snap = Snapshot(
        NOW,
        limits=[
            UsageLimits("claude", "Claude Code", NOW, (LimitWindow("5h", 90.0, NOW + 3600),)),
            UsageLimits("codex", "Codex CLI", NOW, (LimitWindow("5h", 15.0, NOW + 3600),)),
        ],
    )
    res = ask.ask(
        [claude, codex],
        "Review this diff",
        cwd=str(tmp_path),
        role="review",
        dry_run=True,
        load=lambda now: snap,
        which=lambda b: f"/bin/{b}",
    )
    assert (res.status, res.exit_code, res.agent, res.read_only) == ("dry_run", 0, "codex", True)
    assert res.command == ("codex", "--read-only", "--", "Review this diff")


def test_ask_launch_tags_parent_and_role_in_tmux(tmp_path: Path) -> None:
    codex = FakeAgent("codex", "Codex CLI")
    tmux = RecordingTmux()
    res = ask.ask(
        [codex],
        "Check edge cases",
        cwd=str(tmp_path),
        role="review",
        parent="claude:abc-123",
        tmux=tmux,
        load=Snapshot,
        which=lambda b: f"/bin/{b}",
    )
    assert (res.status, res.exit_code, res.pane_id) == ("launched", 0, "%9")
    assert ["set-option", "-p", "-t", "%9", PARENT_OPTION, "claude:abc-123"] in tmux.calls
    assert ["set-option", "-p", "-t", "%9", ROLE_OPTION, "review"] in tmux.calls


def test_ask_wait_uses_non_pausing_exec_returns_reply_and_closes_owned_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    codex = FakeAgent("codex", "Codex CLI")
    tmux = RecordingTmux(tty_map={555: "/dev/ttys009"}, pane_pid=500)
    snaps = iter(
        [
            Snapshot(NOW),
            Snapshot(NOW + 1, sessions=[_session("codex", Status.BUSY)]),
            Snapshot(
                NOW + 2,
                sessions=[_session("codex", Status.WAITING, waiting_for=WaitReason.PERMISSION)],
            ),
            Snapshot(
                NOW + 3, sessions=[_session("codex", Status.IDLE, response="Looks good, 1 bug.")]
            ),
        ]
    )
    notices: list[str] = []
    res = ask.ask(
        [codex],
        "Review diff",
        cwd=str(tmp_path),
        role="review",
        wait=True,
        tmux=tmux,
        load=lambda _now: next(snaps),
        which=lambda b: f"/bin/{b}",
        on_status=notices.append,
        is_descendant=lambda pid, root: pid == 555 and root == 500,
    )
    assert (res.status, res.exit_code, res.closed) == ("done", 0, True)
    assert res.response == "Looks good, 1 bug."
    assert res.session_key == "codex:sid-9"
    assert codex.closed == ["codex:sid-9"]
    assert any("waiting on you (permission)" in n for n in notices)
    # `--wait` launches without the `read _` crash pause wrapper
    launch_call = next(c for c in tmux.calls if c[0] in ("new-window", "new-session"))
    assert "read _" not in launch_call[-1]
    assert launch_call[-1].startswith("exec ")


def test_ask_wait_completes_on_claude_plan_approval_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    claude = FakeAgent("claude", "Claude Code")
    tmux = RecordingTmux(tty_map={555: "/dev/ttys009"}, pane_pid=500)
    snaps = iter(
        [
            Snapshot(NOW),
            Snapshot(
                NOW + 1,
                sessions=[
                    _session(
                        "claude",
                        Status.WAITING,
                        waiting_for=WaitReason.PLAN,
                        response="# Review Plan\n1. Check locking",
                    )
                ],
            ),
        ]
    )
    res = ask.ask(
        [claude],
        "Plan the refactor",
        cwd=str(tmp_path),
        role="plan",
        wait=True,
        tmux=tmux,
        load=lambda _now: next(snaps),
        which=lambda b: f"/bin/{b}",
        is_descendant=lambda pid, root: pid == 555 and root == 500,
    )
    assert (res.status, res.exit_code, res.closed) == ("done", 0, True)
    assert res.response == "# Review Plan\n1. Check locking"
    assert claude.closed == ["claude:sid-9"]


def test_ask_wait_survives_missed_poll_and_never_returns_tool_summary_or_api_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    codex = FakeAgent("codex", "Codex CLI")
    tmux = RecordingTmux(tty_map={555: "/dev/ttys009"}, pane_pid=500)

    step = [0]

    def load_with_blip(_now: float) -> Snapshot:
        step[0] += 1
        if step[0] == 1:
            return Snapshot(NOW)
        if step[0] == 2:
            return Snapshot(
                NOW + 1, sessions=[_session("codex", Status.BUSY, last_action="Bash: ls")]
            )
        if step[0] == 3:
            tmux.tty_map = {}  # transient ps timeout: must NOT end early with "Bash: ls"!
            return Snapshot(
                NOW + 2, sessions=[_session("codex", Status.BUSY, last_action="Bash: ls")]
            )
        tmux.tty_map = {555: "/dev/ttys009"}
        return Snapshot(NOW + 3, sessions=[_session("codex", Status.IDLE, response="Real answer")])

    res = ask.ask(
        [codex],
        "Check",
        cwd=str(tmp_path),
        wait=True,
        keep=True,
        tmux=tmux,
        load=load_with_blip,
        which=lambda b: f"/bin/{b}",
        is_descendant=lambda pid, root: pid == 555 and root == 500,
        is_alive=lambda pid: pid == 555,
    )
    assert (res.status, res.exit_code, res.response) == ("done", 0, "Real answer")

    # synthetic API error fails with exit 1 instead of returning exit 0
    claude = FakeAgent("claude", "Claude Code")
    err_tmux = RecordingTmux(tty_map={555: "/dev/ttys009"}, pane_pid=500)
    err_snaps = iter(
        [
            Snapshot(NOW),
            Snapshot(
                NOW + 1,
                sessions=[_session("claude", Status.IDLE, error="API Error: 529 Overloaded")],
            ),
        ]
    )
    failed = ask.ask(
        [claude],
        "Check",
        cwd=str(tmp_path),
        wait=True,
        tmux=err_tmux,
        load=lambda _now: next(err_snaps),
        which=lambda b: f"/bin/{b}",
        is_descendant=lambda pid, root: pid == 555 and root == 500,
    )
    assert (failed.status, failed.exit_code) == ("failed", 1)
    assert failed.reason == "Claude Code: API Error: 529 Overloaded"


def test_ask_wait_never_matches_or_closes_unrelated_session_on_reused_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [NOW]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(time, "sleep", fake_sleep)
    codex = FakeAgent("codex", "Codex CLI")
    # another session (pid 999, NOT descendant of pane_pid 500) sits on /dev/ttys009
    tmux = RecordingTmux(tty_map={999: "/dev/ttys009"}, pane_pid=500, alive=True)
    other = _session("codex", Status.IDLE, pid=999, started_at=NOW, response="Not yours")
    res = ask.ask(
        [codex],
        "Review",
        cwd=str(tmp_path),
        wait=True,
        timeout=1.0,
        interval=0.5,
        tmux=tmux,
        load=lambda now: Snapshot(now, sessions=[other]),
        which=lambda b: f"/bin/{b}",
        is_descendant=lambda pid, root: pid == 555 and root == 500,
    )
    assert (res.status, res.exit_code) == ("timed_out", events.TIMED_OUT)
    assert codex.closed == []


def test_ask_wait_defaults_timeout_detects_early_exit_and_rejects_oversized_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex = FakeAgent("codex", "Codex CLI")

    huge = ask.ask([codex], "x" * (MAX_PROMPT_BYTES + 1), cwd=str(tmp_path))
    assert (huge.status, huge.exit_code) == ("failed", 2)
    assert "too large" in huge.reason

    clock = [NOW]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    dead_tmux = RecordingTmux(alive=False)
    crashed = ask.ask(
        [codex],
        "Review",
        cwd=str(tmp_path),
        wait=True,
        tmux=dead_tmux,
        load=Snapshot,
        which=lambda b: f"/bin/{b}",
    )
    assert (crashed.status, crashed.exit_code) == ("failed", 1)

    # default timeout triggers even when timeout=None (no indefinite hang)
    live_tmux = RecordingTmux(tty_map={555: "/dev/ttys009"}, pane_pid=500, alive=True)
    timed = ask.ask(
        [codex],
        "Review",
        cwd=str(tmp_path),
        wait=True,
        timeout=None,
        interval=100.0,
        tmux=live_tmux,
        load=lambda now: Snapshot(now, sessions=[_session("codex", Status.BUSY)]),
        which=lambda b: f"/bin/{b}",
        is_descendant=lambda pid, root: pid == 555 and root == 500,
    )
    assert (timed.status, timed.exit_code) == ("timed_out", events.TIMED_OUT)
    assert clock[0] == pytest.approx(NOW + ask.DEFAULT_WAIT_TIMEOUT)


def test_large_prompt_is_staged_via_private_cache_file_and_preserved_verbatim(
    tmp_path: Path,
) -> None:
    payload = "Review this diff:\n'quotes' \"double\" $(uname) `id`\n" + ("+line\n" * 3500) + "\n\n"
    assert len(payload.encode("utf-8")) > 20_000
    line = shell_line(
        ["python3", "-c", "import sys; sys.stdout.write(sys.argv[1])", payload],
        pause_on_fail=False,
    )
    assert line is not None
    assert len(line.encode("utf-8")) < 512  # safely below tmux's ~16 KB IPC limit
    out = subprocess.run(["sh", "-c", line], capture_output=True, text=True, check=True)
    assert out.stdout == payload


def test_tmux_refresh_parses_validated_parent_and_role_links() -> None:
    listing = (
        "%1\t$0\t@1\t/dev/ttys001\t0\twork\tclaude:abc-1\treview\n"
        "%2\t$0\t@2\t/dev/ttys002\t0\twork\tbad;cmd\tBAD ROLE\n"
    )
    tmux = Tmux(
        run=lambda args: listing if args[0] == "list-panes" else "",
        ttys=lambda pids: {11: "/dev/ttys001", 22: "/dev/ttys002"},
    )
    s1 = _session("codex", Status.BUSY, pid=11)
    s2 = Session(
        "antigravity", "Antigravity CLI", "sid-2", 22, "/w", Status.IDLE, "idle", True, NOW, NOW
    )
    tmux.refresh([s1, s2])
    assert tmux.links == {s1.key: ("claude:abc-1", "review")}


def test_ask_cli_dry_run_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from caseback import cli

    monkeypatch.setattr(
        cli,
        "watched_agents",
        lambda args, home: (
            [FakeAgent("claude", "Claude Code"), FakeAgent("codex", "Codex CLI")],
            {},
        ),
    )
    monkeypatch.setattr("caseback.ask.shutil.which", lambda b: f"/bin/{b}")
    code = cli.main(
        ["ask", "--role", "review", "--cwd", str(tmp_path), "--dry-run", "--json", "Check", "diff"]
    )
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert (data["status"], data["agent"], data["read_only"]) == ("dry_run", "codex", True)
    assert data["command"][-1] == "Check diff"


def test_the_largest_prompt_allowed_still_fits_in_one_linux_argument() -> None:
    longest_flag = "--prompt-interactive="  # agy's; Claude and Codex pass it bare after --
    assert MAX_PROMPT_BYTES + len(longest_flag) + 1 < 128 * 1024  # MAX_ARG_STRLEN, with its NUL


def test_ask_wait_says_where_to_look_when_the_session_doesnt_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Codex asks whether to trust a folder new to it before any conversation exists
    clock = iter([NOW, NOW, NOW + 5, NOW + 25, NOW + 30, NOW + 35, NOW + 40])
    monkeypatch.setattr(time, "time", lambda: next(clock, NOW + 40))
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    codex = FakeAgent("codex", "Codex CLI")
    tmux = RecordingTmux(tty_map={555: "/dev/ttys009"}, pane_pid=500)
    snaps = iter(
        [
            Snapshot(NOW, sessions=[_session("codex", Status.NEW)]),
            Snapshot(NOW, sessions=[_session("codex", Status.NEW)]),
            Snapshot(NOW, sessions=[_session("codex", Status.BUSY)]),
            Snapshot(NOW, sessions=[_session("codex", Status.IDLE, response="Looks fine.")]),
        ]
    )
    said: list[str] = []
    res = ask.ask(
        [codex],
        "Review it",
        cwd=str(tmp_path),
        role="review",
        wait=True,
        tmux=tmux,
        load=lambda _now: next(snaps),
        which=lambda b: f"/bin/{b}",
        is_descendant=lambda pid, root: pid == 555 and root == 500,
        on_status=said.append,
    )
    assert (res.status, res.response) == ("done", "Looks fine.")
    assert len(said) == 1
    assert said[0].startswith("Codex CLI hasn't started on the prompt yet")


def test_ask_wait_fails_when_the_turn_ends_without_a_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # you declined the write it asked for, and it stopped there
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    agy = FakeAgent("antigravity", "Antigravity CLI")
    tmux = RecordingTmux(tty_map={555: "/dev/ttys009"}, pane_pid=500)
    snaps = iter(
        [
            Snapshot(NOW),
            Snapshot(NOW, sessions=[_session("antigravity", Status.BUSY)]),
            Snapshot(NOW, sessions=[_session("antigravity", Status.IDLE)]),
        ]
    )
    res = ask.ask(
        [agy],
        "Make a file",
        cwd=str(tmp_path),
        role="review",
        wait=True,
        tmux=tmux,
        load=lambda _now: next(snaps),
        which=lambda b: f"/bin/{b}",
        is_descendant=lambda pid, root: pid == 555 and root == 500,
    )
    assert (res.status, res.exit_code) == ("failed", 1)
    assert res.reason == "Antigravity CLI finished its turn without a reply"
    assert res.closed
