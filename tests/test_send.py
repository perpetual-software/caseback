from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from caseback import config, events, send
from caseback.agents.base import MAX_PROMPT_BYTES
from caseback.model import Activity, Session, Snapshot, Status, WaitReason
from caseback.ui.tmux import Tmux

from conftest import NOW, Run, pane_format, wait_for

ON = config.RoutingConfig(send_enabled=True)
PANE, TTY, PID = "%5", "/dev/ttys005", 700
SENDER_PID = 900


def _session(
    key_id: str = "abc123",
    *,
    agent: str = "claude",
    title: str = "Invoices",
    cwd: str = "/w/invoices",
    pid: int = PID,
    status: Status = Status.IDLE,
    waiting_for: WaitReason | None = None,
    prompt: str = "old prompt",
    prompt_at: float = NOW - 100,
    response: str = "old reply",
    response_at: float = NOW - 90,
    branch: str = "pdf-export",
) -> Session:
    a = Activity(git_branch=branch, last_prompt=prompt, last_prompt_at=prompt_at)
    a.last_response, a.last_response_at = response, response_at
    return Session(
        agent,
        "Claude Code" if agent == "claude" else "Codex CLI",
        key_id,
        pid,
        cwd,
        status,
        status.value,
        True,
        NOW - 1000,
        NOW - 50,
        title=title,
        waiting_for=waiting_for,
        activity=a,
    )


@dataclass
class World:
    """Sessions as caseback reads them, and a tmux pane the target runs in. Enter makes the
    target take what was pasted; `after` then plays the turn, one step per look."""

    sessions: list[Session]
    pane_tty: str = TTY
    dead: bool = False
    in_mode: bool = False
    input_off: bool = False
    bracketed: bool = True
    cursor: str = "> "  # text left of the cursor
    client_activity: float = 0.0
    pasted: list[str] = field(default_factory=list)
    calls: list[list[str]] = field(default_factory=list)
    entered: int = 0
    takes_it: bool = True  # the session records the message once Enter is pressed
    after: list[Callable[[Session], Session]] = field(default_factory=list)
    on_paste: Callable[[World], None] | None = None

    def load(self, now: float) -> Snapshot:
        if self.entered and self.after:
            step = self.after.pop(0)
            self.sessions = [step(s) if s.pid == PID else s for s in self.sessions]
        return Snapshot(now, sessions=list(self.sessions))

    def run(self, args: list[str]) -> str | None:
        self.calls.append(args)
        if args[0] == "paste-buffer" and self.on_paste is not None:
            self.on_paste(self)
        if args[0] == "send-keys":
            self.entered += 1
            if self.takes_it:
                text = self.pasted[-1]
                self.sessions = [_took(s, text) if s.pid == PID else s for s in self.sessions]
        if args[0] == "display-message":
            return self._display(args[-1])
        panes = f"{PANE}\t$1\t@1\t{self.pane_tty}\t0\tw\t\t\n%6\t$1\t@2\t/dev/ttys006\t0\tw\t\t\n"
        clients = f"{PANE}\t{int(self.client_activity)}\n" if "client_activity" in args[-1] else ""
        answers = {
            "list-panes": panes,
            "list-clients": clients,
            "capture-pane": self.cursor + "Ask anything\n",
        }
        return answers.get(args[0], "")

    def _display(self, fmt: str) -> str:
        if "#{bracket_paste_flag}" in fmt:
            flags = (self.dead, self.in_mode, self.input_off, self.bracketed)
            dead, mode, off, paste = ("1" if f else "0" for f in flags)
            return f"{self.pane_tty}\t{PID - 1}\t{dead}\t{mode}\t{off}\t{paste}\n"
        if "#{cursor_flag}" in fmt:
            return f"1\t{len(self.cursor)}\t20\n"
        return ""

    def feed(self, args: list[str], text: str) -> bool:
        self.calls.append(args)
        self.pasted.append(text)
        return True

    def tmux(self) -> Tmux:
        return Tmux(
            run=self.run, ttys=lambda pids: dict.fromkeys(pids, self.pane_tty), feed=self.feed
        )


def _took(s: Session, text: str) -> Session:
    a = replace(s.activity or Activity(), last_prompt=text, last_prompt_at=NOW + 10)
    return replace(s, status=Status.BUSY, activity=a)


def _replied(text: str, *, at: float = NOW + 20) -> Callable[[Session], Session]:
    def step(s: Session) -> Session:
        a = replace(s.activity or Activity(), last_response=text, last_response_at=at)
        a.last_turn_end = at
        return replace(s, status=Status.IDLE, activity=a)

    return step


def _busy(s: Session) -> Session:
    return replace(s, status=Status.BUSY)


def _send(
    world: World, target: str = "invoices", message: str = "Add the fix", **kw: object
) -> send.SendResult:
    options: dict[str, object] = {
        "load": world.load,
        "cfg": ON,
        "tmux": world.tmux(),
        "my_pid": 1234,
        "ancestors_of": lambda pid: [1000, 999],
        "in_fg": lambda pid: True,
        "is_alive": lambda pid: True,
        "sleep": lambda s: None,
    }
    options.update(kw)
    return send.send(target, message, **options)  # type: ignore[arg-type]


def _typed(world: World) -> list[str]:
    return [c[0] for c in world.calls if c[0] in ("load-buffer", "paste-buffer", "send-keys")]


# ── what it sends ─────────────────────────────────────────────────────────────
def test_sends_to_the_idle_session_and_sees_it_arrive() -> None:
    world = World([_session()])
    res = _send(world, terminal=True)
    assert (res.status, res.exit_code) == ("sent", 0)
    assert _typed(world) == ["load-buffer", "paste-buffer", "send-keys"]
    paste = next(c for c in world.calls if c[0] == "paste-buffer")
    assert paste[1:3] == ["-p", "-d"]
    assert paste[-2:] == ["-t", PANE]
    # a space after it, so no completion is left open where Enter is pressed
    assert world.pasted == [f"[caseback message {res.message_id} from a terminal] Add the fix "]
    assert res.message == f"[caseback message {res.message_id} from a terminal] Add the fix"
    assert res.session is not None
    assert res.session.key == "claude:abc123"
    assert res.to_dict()["session_key"] == "claude:abc123"


def test_a_message_over_several_lines_starts_on_a_line_of_its_own() -> None:
    world = World([_session()])
    res = _send(world, message="first\r\nsecond\tthird\x1b[201~ fourth\x07")
    head, _, body = world.pasted[0].partition("\n\n")
    assert head == f"[caseback message {res.message_id} from an unknown sender]"
    assert body == "first\nsecond    third[201~ fourth "  # no escape can end the paste early


def test_the_session_it_comes_from_is_named_and_never_the_target() -> None:
    sender = _session("me1", title="Billing invoices launch", cwd="/w/site", pid=1000)
    world = World([sender, _session()])
    res = _send(world)
    assert res.status == "sent"
    assert res.sender == "claude:me1"
    assert world.pasted[0].startswith(
        f'[caseback message {res.message_id} from Claude Code session "Billing invoices launch"'
        " (claude:me1) in /w/site] "
    )


def test_a_sender_out_of_the_process_tree_is_named_by_its_agents_variable() -> None:
    codex = _session("th1", agent="codex", title="Fix login", cwd="/w/web", pid=1500)
    world = World([codex, _session()])
    res = _send(world, "claude:abc123", env_keys=["codex:th1"])
    assert res.sender == "codex:th1"
    assert 'from Codex CLI session "Fix login" (codex:th1) in /w/web]' in world.pasted[0]


def test_the_process_tree_beats_a_variable_inherited_from_elsewhere() -> None:
    mine = _session("me1", title="Mine", pid=1000)
    other = _session("far", agent="codex", title="Far", pid=1500)
    world = World([mine, other, _session()])
    assert _send(world, "claude:abc123", env_keys=["codex:far"]).sender == "claude:me1"


def test_variables_naming_several_sessions_name_none() -> None:
    a = _session("a", agent="codex", title="A", pid=1500)
    b = _session("b", title="B", pid=1600)
    world = World([a, b, _session()])
    res = _send(
        world, "claude:abc123", env_keys=["codex:a", "claude:b"], ancestors_of=lambda pid: []
    )
    assert res.sender == ""
    assert world.pasted[0].startswith(f"[caseback message {res.message_id} from an unknown")


def test_a_message_to_the_session_it_comes_from_is_refused() -> None:
    world = World([_session("me1", title="Invoices", pid=1000)])
    res = _send(world)
    assert (res.exit_code, res.reason) == (2, "that's the session this runs in")
    assert _typed(world) == []


def test_words_naming_several_sessions_are_refused_with_the_choices() -> None:
    world = World([_session("a1"), _session("b2", agent="codex", pid=701)])
    res = _send(world)
    assert res.exit_code == 2
    assert [m.key for m in res.matches] == ["claude:a1", "codex:b2"]
    assert res.to_dict()["matches"][1]["session_key"] == "codex:b2"
    assert _typed(world) == []


def test_a_key_or_the_start_of_one_picks_one_session() -> None:
    world = World([_session("a1b2c3"), _session("a1zz", pid=701)])
    res = _send(world, "claude:a1b2")
    assert res.session is not None
    assert res.session.key == "claude:a1b2c3"


def test_words_match_titles_folders_and_branches_not_prompts() -> None:
    s = _session(prompt="ask the billing session", branch="pdf-export")
    assert send.named(s, "invoices pdf")
    assert send.named(s, "INVOICES")
    assert not send.named(s, "billing")
    assert not send.named(s, "")


def test_no_matching_session_says_how_to_list_them() -> None:
    res = _send(World([_session()]), "nothing-like-it")
    assert res.exit_code == 1
    assert "caseback send --list" in res.reason


@pytest.mark.parametrize(
    ("message", "target", "why"),
    [
        ("   \x00 ", "invoices", "the message is empty"),
        ("x" * (MAX_PROMPT_BYTES + 1), "invoices", "the message is too large"),
        ("hello", "  ", "say which session"),
    ],
)
def test_requests_that_cant_be_right(message: str, target: str, why: str) -> None:
    world = World([_session()])
    res = _send(world, target, message)
    assert res.exit_code == 2
    assert res.reason.startswith(why)
    assert _typed(world) == []


def test_it_is_off_until_turned_on() -> None:
    world = World([_session()])
    res = _send(world, cfg=config.RoutingConfig())
    assert res.exit_code == 2
    assert "[send]\nenabled = true" in res.reason
    assert world.calls == []


def test_without_tmux_it_says_so() -> None:
    res = send.send("x", "y", load=World([]).load, cfg=ON, which=lambda name: None)
    assert (res.exit_code, res.reason) == (1, "caseback send needs tmux")


def test_dry_run_types_nothing() -> None:
    world = World([_session()])
    res = _send(world, dry_run=True)
    assert (res.status, res.exit_code) == ("dry_run", 0)
    assert res.message.endswith("] Add the fix")
    assert _typed(world) == []


# ── when it won't type ──────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("change", "why", "can_wait"),
    [
        ({"status": Status.BUSY}, "Claude Code is working", True),
        ({"status": Status.WATCHING}, "Claude Code is working", True),
        (
            {"status": Status.WAITING, "waiting_for": WaitReason.PERMISSION},
            "Claude Code is waiting on you (permission)",
            True,
        ),
        ({"status": Status.NEW}, "Claude Code hasn't started a conversation", True),
        (
            {"status": Status.OTHER, "raw_status": "conversation not known yet"},
            "Claude Code isn't waiting for a prompt (conversation not known yet)",
            False,
        ),
    ],
)
def test_only_a_session_waiting_for_its_next_prompt_is_typed_into(
    change: dict[str, object], why: str, can_wait: bool
) -> None:
    world = World([replace(_session(), **change)])  # type: ignore[arg-type]
    res = _send(world)
    assert res.exit_code == 1
    assert res.reason.startswith(why)
    assert ("--queue waits" in res.reason) is can_wait
    assert _typed(world) == []


@pytest.mark.parametrize(
    ("world_change", "why"),
    [
        ({"dead": True}, f"its tmux pane {PANE} has gone"),
        ({"input_off": True}, "input to its tmux pane"),
        ({"in_mode": True}, "its tmux pane %5 is scrolled back (copy mode)"),
        ({"client_activity": 10**10}, "someone is typing in its tmux pane"),
        ({"cursor": "> half a thought"}, "its prompt box doesn't look empty"),
    ],
)
def test_a_pane_that_cant_take_it_now_is_left_alone(
    world_change: dict[str, object], why: str
) -> None:
    world = World([_session()], **world_change)  # type: ignore[arg-type]
    res = _send(world)
    assert res.exit_code == 1
    assert res.reason.startswith(why)
    assert _typed(world) == []


def test_a_session_outside_tmux_cant_be_reached() -> None:
    world = World([replace(_session(), entrypoint="claude-desktop")], pane_tty="/dev/ttys099")
    res = _send(world, tmux=Tmux(run=world.run, ttys=lambda pids: {PID: TTY}, feed=world.feed))
    assert res.reason == (
        "it isn't running in tmux (it runs in claude-desktop), so caseback can't type into it"
    )


def test_something_else_in_the_foreground_is_left_alone() -> None:
    world = World([_session()])
    res = _send(world, in_fg=lambda pid: False)
    assert res.reason.startswith("something other than Claude Code is running in its terminal")
    assert _typed(world) == []


def test_several_lines_need_a_paste_taken_as_one_piece() -> None:
    world = World([_session()], bracketed=False)
    res = _send(world, message="one\ntwo")
    assert res.exit_code == 1
    assert "put it on one line" in res.reason
    assert _send(World([_session()], bracketed=False), message="one line").status == "sent"


def test_a_tmux_that_cant_say_about_pastes_is_trusted_with_several_lines() -> None:
    world = World([_session()])
    tmux = world.tmux()
    tmux.run = lambda args: (
        f"{TTY}\t{PID - 1}\t0\t0\t0\t\n"  # tmux 3.4: #{bracket_paste_flag} is empty
        if args[0] == "display-message" and "#{bracket_paste_flag}" in args[-1]
        else world.run(args)
    )
    assert _send(world, message="one\ntwo", tmux=tmux).status == "sent"


@pytest.mark.parametrize("left", ["> ", "\u276f ", "\u203a", " > "])
def test_an_empty_prompt_box_shows_only_its_mark(left: str) -> None:
    assert send._prompt_problem(left) is None


@pytest.mark.parametrize(
    ("left", "why"),
    [
        ("> x", "its prompt box doesn't look empty ('> x' is left of the cursor)"),
        ("\u276f fix the", "its prompt box doesn't look empty"),
        ("! ", "its prompt box doesn't look empty ('!' is left of the cursor)"),  # a shell
        ("> /", "its prompt box doesn't look empty"),
        ("x", "its prompt box doesn't look empty"),
        ("   ", "caseback can't see its prompt box (no prompt left of the cursor)"),
        (None, "caseback can't see its prompt box (the cursor is hidden)"),
    ],
)
def test_anything_else_at_the_prompt_holds_it_back(left: str | None, why: str) -> None:
    problem = send._prompt_problem(left)
    assert problem is not None
    assert problem.reason.startswith(why)
    assert problem.can_wait


# ── --queue ─────────────────────────────────────────────────────────────────
def test_queue_waits_until_the_session_is_free() -> None:
    busy = replace(_session(), status=Status.BUSY)
    world = World([busy])
    looks = iter([world.sessions, [_session()]])
    told: list[str] = []

    def load(now: float) -> Snapshot:
        if not world.entered:
            world.sessions = next(looks, world.sessions)
        return Snapshot(now, sessions=list(world.sessions))

    res = _send(world, load=load, queue=True, timeout=60, on_status=told.append)
    assert res.status == "sent"
    assert told == ["waiting to send: Claude Code is working"]


def test_queue_gives_up_at_the_timeout_having_sent_nothing() -> None:
    world = World([replace(_session(), status=Status.BUSY)])
    res = _send(world, queue=True, timeout=0)
    assert (res.status, res.exit_code) == ("timed_out", events.TIMED_OUT)
    assert "nothing was sent" in res.reason
    assert _typed(world) == []


def test_queue_doesnt_wait_for_what_wont_change() -> None:
    world = World([_session()], input_off=True)
    assert _send(world, queue=True, timeout=60).exit_code == 1


# ── typing it ───────────────────────────────────────────────────────────────
def test_enter_isnt_pressed_if_the_session_left_its_pane() -> None:
    world = World([_session()])

    def agent_exits(w: World) -> None:
        w.pane_tty = "/dev/ttys077"  # the pane's terminal is something else's now

    world.on_paste = agent_exits
    res = _send(world)
    assert res.exit_code == 1
    assert "Enter wasn't pressed" in res.reason
    assert world.entered == 0


def test_a_message_the_session_never_records_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(send, "CONFIRM_SECONDS", 0.0)
    world = World([_session()], takes_it=False)
    res = _send(world)
    assert res.exit_code == 1
    assert "hasn't recorded it" in res.reason
    assert world.entered == 1  # pressed once, never again


def test_an_earlier_prompt_doesnt_count_as_arriving(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(send, "CONFIRM_SECONDS", 0.0)
    old = _session(prompt="[caseback message ffffff from a terminal] earlier")
    res = _send(World([old], takes_it=False))
    assert res.status == "failed"


# ── --wait ──────────────────────────────────────────────────────────────────
def test_wait_gives_the_reply_to_this_message_not_the_one_before() -> None:
    world = World([_session()], after=[_busy, _busy, _replied("Added it to the PR")])
    res = _send(world, wait=True, timeout=60)
    assert (res.status, res.exit_code, res.response) == ("done", 0, "Added it to the PR")


def test_wait_without_a_new_reply_fails() -> None:
    def errored(s: Session) -> Session:
        a = replace(s.activity or Activity(), last_error="API error", last_turn_end=NOW + 30)
        return replace(s, status=Status.IDLE, activity=a)

    world = World([_session()], after=[_busy, errored])
    res = _send(world, wait=True, timeout=60)
    assert (res.status, res.exit_code, res.reason) == ("failed", 1, "Claude Code: API error")


def test_wait_says_when_the_session_waits_on_you() -> None:
    def asks(s: Session) -> Session:
        return replace(s, status=Status.WAITING, waiting_for=WaitReason.PERMISSION)

    told: list[str] = []
    world = World([_session()], after=[asks, asks, _replied("done")])
    res = _send(world, wait=True, timeout=60, on_status=told.append)
    assert res.response == "done"
    assert told == [f"Claude Code is waiting on you (permission) in tmux pane {PANE}"]


def test_wait_takes_a_plan_to_approve_as_the_reply() -> None:
    def plan(s: Session) -> Session:
        a = replace(s.activity or Activity(), last_response="1. do it", last_response_at=NOW + 15)
        return replace(s, status=Status.WAITING, waiting_for=WaitReason.PLAN, activity=a)

    world = World([_session()], after=[plan])
    assert _send(world, wait=True, timeout=60).response == "1. do it"


def test_wait_gives_up_at_the_timeout() -> None:
    world = World([_session()], after=[_busy] * 5)
    res = _send(world, wait=True, timeout=0)
    assert (res.status, res.exit_code) == ("timed_out", events.TIMED_OUT)


def test_wait_reports_a_session_that_ends_before_replying() -> None:
    def gone(s: Session) -> Session:
        return replace(s, alive=False)

    world = World([_session()], after=[_busy, gone])
    res = _send(world, wait=True, timeout=60, is_alive=lambda pid: _running(world, pid))
    assert (res.exit_code, res.reason) == (1, "Claude Code ended before replying")


def _running(world: World, pid: int) -> bool:
    return all(s.alive for s in world.sessions if s.pid == pid)


def _missing_on(world: World, *looks: int) -> Callable[[float], Snapshot]:
    """`world.load`, but the scan misses every session on the given looks after Enter (a
    slow `ps`, say), while the processes go on."""
    seen = 0

    def load(now: float) -> Snapshot:
        nonlocal seen
        snap = world.load(now)
        if world.entered:
            seen += 1
            if seen in looks:
                return Snapshot(now, sessions=[])
        return snap

    return load


def _says(text: str, *, at: float = NOW + 12) -> Callable[[Session], Session]:
    def step(s: Session) -> Session:
        a = replace(s.activity or Activity(), last_response=text, last_response_at=at)
        return replace(s, status=Status.BUSY, activity=a)

    return step


def test_one_scan_that_misses_the_session_doesnt_end_the_wait() -> None:
    # it wrote a line before using tools, then one scan missed it: that line isn't the reply
    said = _says("Let me check the file")
    world = World([_session()], after=[said, said, said, _replied("Added it")])
    res = _send(world, wait=True, timeout=60, load=_missing_on(world, 2))
    assert (res.status, res.exit_code, res.response) == ("done", 0, "Added it")


def test_a_process_now_running_another_conversation_has_ended_this_one() -> None:
    def cleared(s: Session) -> Session:
        return replace(s, session_id="new456")  # `/clear`: same process, new conversation

    world = World([_session()], after=[_busy, cleared])
    res = _send(world, wait=True, timeout=60)
    assert (res.exit_code, res.reason) == (1, "Claude Code ended before replying")


def test_one_scan_that_misses_the_session_after_enter_doesnt_fail_the_send() -> None:
    world = World([_session()])
    res = _send(world, load=_missing_on(world, 1))
    assert (res.status, res.exit_code) == ("sent", 0)
    assert world.entered == 1


class Clock:
    """A clock that `sleep` moves on, so a test can see how long `send` would sleep."""

    def __init__(self) -> None:
        self.now = NOW
        self.naps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.naps.append(round(seconds, 6))
        self.now += seconds


def test_queue_sends_nothing_once_the_timeout_has_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr(send, "time", clock)
    world = World([replace(_session(), status=Status.BUSY)])
    looks = iter([world.sessions, [_session()]])  # free on the look after the timeout

    def load(now: float) -> Snapshot:
        world.sessions = next(looks, world.sessions)
        return Snapshot(now, sessions=list(world.sessions))

    res = _send(world, load=load, queue=True, timeout=5, interval=30, sleep=clock.sleep)
    assert (res.status, res.exit_code) == ("timed_out", events.TIMED_OUT)
    assert _typed(world) == []
    assert clock.naps == [5.0]  # slept only until the timeout, not the whole interval


def test_wait_looks_a_last_time_at_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr(send, "time", clock)
    world = World([_session()], after=[_busy, _busy, _replied("Added it", at=NOW + 14)])
    res = _send(world, wait=True, timeout=5, interval=30, sleep=clock.sleep)
    assert (res.status, res.response) == ("done", "Added it")
    assert clock.naps == [1.0, 4.0]  # seeing it took the message, then until the timeout


def test_queue_isnt_ended_by_one_scan_that_misses_the_session() -> None:
    busy = replace(_session(), status=Status.BUSY)
    world = World([busy])
    looks = iter([world.sessions, [], [_session()]])

    def load(now: float) -> Snapshot:
        if not world.entered:
            world.sessions = next(looks, world.sessions)
        return Snapshot(now, sessions=list(world.sessions))

    assert _send(world, load=load, queue=True, timeout=60).status == "sent"


@pytest.mark.parametrize("change", ["in_mode", "input_off"])
def test_enter_isnt_pressed_in_a_pane_that_changed_as_it_was_pasted(change: str) -> None:
    world = World([_session()])
    world.on_paste = lambda w: setattr(w, change, True)
    res = _send(world)
    assert "Enter wasn't pressed" in res.reason
    assert world.entered == 0


# ── --list ──────────────────────────────────────────────────────────────────
def test_list_says_which_sessions_can_take_a_message() -> None:
    world = World([_session(), _session("b2", agent="codex", pid=701, status=Status.BUSY)])
    rows = send.listing(world.sessions, "", world.tmux(), sender=None, in_fg=lambda pid: True)
    assert [(r["session_key"], r["ready"]) for r in rows] == [
        ("claude:abc123", True),
        ("codex:b2", False),
    ]
    assert rows[1]["reason"] == "Codex CLI is working"
    assert send.listing(world.sessions, "codex", world.tmux(), sender=None) == rows[1:]


# ── config ──────────────────────────────────────────────────────────────────
def test_config_turns_send_on(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[send]\nenabled = true\n")
    assert config.load_config(path).send_enabled
    assert not config.load_config(tmp_path / "missing.toml").send_enabled


@pytest.mark.parametrize(
    ("text", "warning"),
    [
        ('[send]\nenabled = "yes"\n', "[send] enabled should be true or false"),
        ("[send]\nenable = true\n", "[send]: unknown key 'enable'"),
        ('send = "on"\n', "send should be a table"),
    ],
)
def test_config_send_mistakes_leave_it_off(tmp_path: Path, text: str, warning: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(text)
    cfg = config.load_config(path)
    assert not cfg.send_enabled
    assert any(w.startswith(warning) for w in cfg.warnings)


def test_tmux_out_of_reach_from_inside_it_is_blamed_on_a_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World([_session()])
    no_server = Tmux(run=lambda args: None, ttys=lambda pids: {}, feed=world.feed)
    monkeypatch.delenv("TMUX", raising=False)
    assert _send(world, tmux=no_server).reason == (
        "no tmux server is running, so no session can be reached"
    )
    monkeypatch.setenv("TMUX", "/tmp/tmux-501/default,1,0")
    assert _send(world, tmux=no_server).reason.startswith(
        "caseback can't reach tmux from here: a sandbox may be in the way"
    )


def test_wait_does_not_return_a_different_turns_answer() -> None:
    def unrelated(s: Session) -> Session:
        return _session(
            prompt="unrelated", prompt_at=NOW + 30, response="wrong answer", response_at=NOW + 40
        )

    world = World([_session()], after=[_busy, unrelated])
    res = _send(world, wait=True, timeout=60)
    assert res.exit_code == 1
    assert not res.response
    assert "another prompt" in res.reason


def test_delivery_confirmation_shares_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr(send, "time", clock)
    world = World([_session()], takes_it=False)
    res = _send(world, wait=True, timeout=1.5, sleep=clock.sleep)
    assert res.exit_code == events.TIMED_OUT
    assert "unconfirmed" in res.reason
    assert clock.naps == [1, 0.5]
    assert world.entered == 1


def test_concurrent_send_cannot_paste_until_confirmation() -> None:
    def second(w: World) -> None:
        w.on_paste = None
        res = _send(w, message="another request")
        assert res.exit_code == 1
        assert "in progress" in res.reason

    world = World([_session()], on_paste=second)
    assert _send(world).status == "sent"
    assert len(world.pasted) == world.entered == 1
    world.sessions = [_session()]
    assert _send(world).status == "sent"


def test_a_previous_answer_with_the_same_timestamp_is_not_a_reply() -> None:
    def lagging(s: Session) -> Session:
        return replace(s, status=Status.IDLE)

    world = World([_session(response_at=NOW + 10)], after=[lagging, _replied("new answer")])
    result = _send(world, wait=True, timeout=5)
    assert result.response == "new answer"


def test_ending_while_busy_does_not_turn_progress_into_a_final_reply() -> None:
    world = World([_session()], after=[_busy, _says("Checking"), lambda s: replace(s, alive=False)])
    result = _send(world, wait=True, timeout=5, is_alive=lambda pid: _running(world, pid))
    assert result.exit_code == 1
    assert not result.response


def test_timeout_during_paste_leaves_the_text_unsent(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr(send, "time", clock)
    world = World([_session()], on_paste=lambda w: clock.sleep(2))
    result = _send(world, wait=True, timeout=1, sleep=clock.sleep)
    assert result.exit_code == events.TIMED_OUT
    assert world.entered == 0
    assert "unsent" in result.reason


@pytest.mark.parametrize("duplicate", [True, False])
def test_recheck_refuses_a_resumed_conversation_in_another_process(duplicate: bool) -> None:
    original = _session()
    resumed = _session(pid=PID + 1)
    world = World([original])
    scans = iter([[original], [original, resumed] if duplicate else [resumed]])

    def load(now: float) -> Snapshot:
        return Snapshot(now, sessions=next(scans))

    result = _send(world, load=load, queue=True, timeout=5)
    assert result.exit_code == 1
    assert not world.pasted


def test_disabled_or_duplicate_sessions_are_never_listed_ready() -> None:
    world = World([_session()])
    [row] = send.listing(
        world.sessions, "", world.tmux(), sender=None, enabled=False, in_fg=lambda _: True
    )
    assert not row["ready"]
    assert "off" in row["reason"]
    world.sessions.append(_session(pid=PID + 1))
    assert all(
        not row["ready"]
        for row in send.listing(world.sessions, "", world.tmux(), sender=None, in_fg=lambda _: True)
    )


def test_pinned_dashboard_target_cannot_be_replaced_or_prefix_matched() -> None:
    original = _session()
    for changed in (
        _session(pid=PID + 1),
        _session(key_id="abc123-extra"),
        replace(original, started_at=NOW),
    ):
        world = World([changed])
        result = _send(world, target=original.key, expected=original)
        assert "selected session changed" in result.reason
        assert not _typed(world)


def test_history_only_keeps_confirmed_messages_and_their_verified_replies() -> None:
    from caseback import messaging

    cfg = replace(ON, send_history=True)
    _send(World([_session()]))
    _send(World([_session()]), cfg=cfg, dry_run=True)
    _send(World([_session(status=Status.BUSY)]), cfg=cfg)
    assert not messaging.history_path().exists()
    world = World([_session()], after=[_replied("Got it")])
    result = _send(world, cfg=cfg, wait=True, terminal=True)
    [row] = messaging.history()
    assert row["id"] == result.message_id
    assert (row["sender"], row["message"], row["response"], row["status"]) == (
        "terminal",
        "Add the fix",
        "Got it",
        "done",
    )
    assert messaging.history_path().stat().st_mode & 0o077 == 0


def test_history_is_bounded_and_local(monkeypatch: pytest.MonkeyPatch) -> None:
    from caseback import messaging

    monkeypatch.setattr(messaging, "MAX_ENTRIES", 2)
    for message in ("first", "second", "third" * 120):
        _send(World([_session()]), cfg=replace(ON, send_history=True), message=message)
    newest, older = messaging.history()
    assert older["message"] == "second"
    assert len(newest["message"]) == messaging.PREVIEW
    assert newest["message"].endswith("…")


def test_message_round_trip_in_disposable_tmux(real_tmux: Run, tmp_path: Path) -> None:
    import shlex
    import sys

    from caseback import messaging
    from caseback.ui import tmux as tmux_module
    from test_tmux import PROMPT_SCRIPT

    script = tmp_path / "receiver.py"
    out = tmp_path / "prompt"
    script.write_text(PROMPT_SCRIPT)
    line = "exec " + shlex.join([sys.executable, str(script), str(out)])
    pane = real_tmux(["new-session", "-d", "-P", "-F", "#{pane_id}", "sh", "-c", line])
    assert pane
    pane_id = pane.strip()

    def feed(args: list[str], text: str) -> bool:
        return tmux_module.feed_tmux(["-L", "restart-test", "-f", "/dev/null", *args], text)

    tmux = Tmux(run=real_tmux, feed=feed)
    assert wait_for(lambda: tmux.before_cursor(pane_id) == ">")
    pid = int(pane_format(real_tmux, pane_id, "#{pane_pid}"))
    target = _session(pid=pid)

    def load(now: float) -> Snapshot:
        current = target
        if out.exists() and out.stat().st_size:
            text = out.read_bytes().removeprefix(b"\x1b[200~").removesuffix(b"\x1b[201~\r").decode()
            current = _replied("Verified reply")(_took(current, text))
        return Snapshot(now, sessions=[current])

    result = send.send(
        target.key,
        "check receipt",
        tmux=tmux,
        terminal=True,
        load=load,
        cfg=replace(ON, send_history=True),
        expected=target,
        wait=True,
        interval=0.2,
        timeout=5,
    )
    assert result.status == "done", result.reason
    assert b"check receipt" in out.read_bytes()
    assert messaging.history()[0]["response"] == "Verified reply"


@pytest.mark.parametrize("history", [False, True])
def test_wait_rejects_send_back_and_collects_final_claude_reply_while_watching(
    tmp_path: Path, history: bool
) -> None:
    from caseback import messaging
    from caseback.agents.claude.transcript import Transcript

    from conftest import iso, prompt, said, write_jsonl

    origin = _session("origin", title="Reports", pid=1000, status=Status.BUSY)
    cfg = replace(ON, send_history=history)

    def reply(session: Session) -> Session:
        assert session.activity is not None
        # The receiving agent tries a separate queued return while its caller waits.
        reverse = World([origin, session])
        result = _send(
            reverse,
            target=origin.key,
            cfg=cfg,
            queue=True,
            ancestors_of=lambda _: [PID],
            sleep=lambda _: pytest.fail("circular wait"),
        )
        assert result.exit_code == 1
        assert "final reply" in result.reason
        assert not _typed(reverse)
        if history:
            [row] = messaging.history()
            assert row["status"] == "awaiting_reply"
        path = tmp_path / "response.jsonl"
        answer = said("Ready", NOW + 20)
        answer["message"]["stop_reason"] = "end_turn"
        write_jsonl(
            path,
            [
                prompt(session.activity.last_prompt, NOW + 10),
                answer,
                {
                    "type": "system",
                    "subtype": "turn_duration",
                    "durationMs": 10000,
                    "timestamp": iso(NOW + 21),
                },
            ],
        )
        tr = Transcript(path)
        tr.update(NOW + 22)
        return replace(session, status=Status.WATCHING, activity=tr.activity)

    world = World([origin, _session()], after=[_busy, reply, _replied("too late")])
    result = _send(world, wait=True, queue=True, cfg=cfg, timeout=10)
    assert result.response == "Ready"
    assert "Sender is waiting" in world.pasted[0]
    assert world.entered == 1
    assert not messaging.circular_wait("claude:abc123", origin.key)
    if history:
        [row] = messaging.history()
        assert (row["status"], row["response"]) == ("done", "Ready")
    else:
        assert not messaging.history_path().exists()


@pytest.mark.parametrize(("final", "end"), [(False, NOW + 15), (True, 0), (True, NOW + 11)])
def test_watching_requires_final_text_and_a_matching_turn_end(final: bool, end: float) -> None:
    def watching(s: Session) -> Session:
        s = _says("checking")(s)
        assert s.activity
        s.activity.response_final = final
        s.activity.last_turn_end = end
        return replace(s, status=Status.WATCHING)

    world = World([_session()], after=[watching, watching, _replied("complete")])
    assert _send(world, wait=True, timeout=5).response == "complete"


def test_wait_detects_longer_cycles_and_releases_locks_on_exit() -> None:
    from caseback import messaging

    with messaging.active_send("aabbcc", "a", "b"), messaging.active_send("ddeeff", "b", "c"):
        assert messaging.circular_wait("c", "a")
        assert not messaging.circular_wait("d", "a")
        assert not messaging.circular_wait("a", "b")
    assert not messaging.circular_wait("c", "a")


@pytest.mark.parametrize("queued", [True, False])
def test_interrupted_history_distinguishes_queue_from_confirmed_delivery(queued: bool) -> None:
    from caseback import messaging

    def cancel(_: float) -> None:
        if not queued and not world.entered:
            return
        if not messaging.history_path().exists():
            return
        [row] = messaging.history()
        assert row["status"] == ("queued" if queued else "awaiting_reply")
        raise KeyboardInterrupt

    world = World([_session(status=Status.BUSY if queued else Status.IDLE)])
    with pytest.raises(KeyboardInterrupt):
        _send(world, wait=True, queue=queued, cfg=replace(ON, send_history=True), sleep=cancel)
    [row] = messaging.history()
    assert row["status"] == ("interrupted" if queued else "reply_interrupted")
    assert row["message"] == ("" if queued else "Add the fix")
    assert world.entered == int(not queued)
    assert not row["response"]


def test_queue_timeout_does_not_save_unsent_text() -> None:
    from caseback import messaging

    world = World([_session(status=Status.BUSY)])
    _send(world, queue=True, timeout=0, cfg=replace(ON, send_history=True))
    [row] = messaging.history()
    assert row["status"] == "delivery_timed_out"
    assert "Add the fix" not in messaging.history_path().read_text()


def test_wait_registration_dies_with_the_sender_process() -> None:
    import subprocess
    import sys

    from caseback import messaging

    # Simulate a shell killed without running context manager cleanup.
    code = """
import os
from caseback import messaging
with messaging.active_send('abc123', 'claude:first', 'claude:second'):
    print('ready', flush=True)
    input()
    os._exit(0)
"""
    with subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as process:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        try:
            assert messaging.circular_wait("claude:second", "claude:first")
            [lock] = messaging.history_path().parent.glob("active-*.lock")
            assert "claude" not in lock.name
            assert lock.stat().st_size == 0
        finally:
            process.communicate("\n", timeout=5)
    assert process.returncode == 0
    assert not messaging.circular_wait("claude:second", "claude:first")


def test_wait_rejects_replacement_process_even_with_the_same_tag() -> None:
    def replaced(session: Session) -> Session:
        return replace(_replied("wrong process")(session), pid=PID + 1)

    for during_confirmation in (True, False):
        world = World([_session()], after=[replaced] if during_confirmation else [_busy, replaced])
        result = _send(world, wait=True, timeout=5)
        assert result.status == "failed"
        assert not result.response
        assert "changed process" in result.reason
        assert result.pane_id == PANE


def test_passive_wait_omits_do_not_use_caseback_send_hint() -> None:
    world = World([_session()], after=[_busy, _replied("All set")])
    result = _send(
        world,
        wait=True,
        announce_wait=False,
        cfg=replace(ON, send_history=True),
        timeout=5,
    )
    assert result.status == "done"
    assert result.response == "All set"
    assert "Sender is waiting" not in world.pasted[0]
    assert "Do not use caseback send" not in world.pasted[0]


def test_dry_run_rejects_circular_wait() -> None:
    from caseback import messaging

    origin = _session("origin", title="Origin", pid=1000, status=Status.IDLE)
    target = _session("target", title="Target", pid=PID, status=Status.IDLE)
    world = World([origin, target])
    with messaging.active_send("aabbcc", origin.key, target.key):
        res = _send(
            world,
            target=origin.key,
            dry_run=True,
            ancestors_of=lambda _: [PID],
        )
    assert res.status == "failed"
    assert "circular wait" in res.reason


def test_stale_unlocked_active_lock_files_are_swept() -> None:
    import os
    import time

    from caseback import messaging

    folder = messaging.history_path().parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    stale = folder / (
        f"active-aabbcc-{messaging._digest('a')}-{messaging._digest('b')}-leftover.lock"
    )
    stale.write_bytes(b"")
    old = time.time() - messaging._STALE_LOCK_SECONDS - 5.0
    os.utime(stale, (old, old))
    assert not messaging.circular_wait("b", "a")
    assert not stale.exists()
