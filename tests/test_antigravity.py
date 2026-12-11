"""The Antigravity CLI adapter, against agy files made here (never real ones)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from caseback.agents.antigravity import AntigravityCLI, models, processes, store, usage
from caseback.agents.antigravity.processes import Process
from caseback.agents.antigravity.sessions import transcript_path
from caseback.agents.antigravity.transcript import Transcript
from caseback.agents.base import AgentOptions
from caseback.agents.contract import check_agent
from caseback.agents.io import parse_timestamp
from caseback.model import Status, WaitReason

from conftest import NOW

A = "11111111-2222-4333-8444-555555555555"
B = "66666666-7777-4888-9999-aaaaaaaaaaaa"
RUNNING, IDLE = store.RUNNING, store.IDLE


class FakeAgy:
    """An `~/.gemini/antigravity-cli` folder and the `agy` processes using it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True)
        self.running: list[Process] = []
        db = sqlite3.connect(root / "conversation_summaries.db")
        db.execute("PRAGMA journal_mode=WAL")  # as agy's are
        db.execute(
            "CREATE TABLE conversation_summaries (conversation_id text, title text,"
            " preview text, step_count integer, last_modified_time datetime,"
            " workspace_uris text, status text, parent_conversation_id text,"
            " nesting_depth integer, not_fully_idle numeric, killed numeric,"
            " agent_name text)"
        )
        db.commit()
        db.close()

    def conversation(
        self,
        cid: str,
        title: str,
        cwd: str,
        status: str = IDLE,
        *,
        modified: str = "2026-12-09 07:59:00+00:00",
        not_fully_idle: bool = False,
        parent: str = "",
        newest_step: int = 3,
        kind: str = "",
        killed: bool = False,
    ) -> None:
        db = sqlite3.connect(self.root / "conversation_summaries.db")
        db.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
            (cid, title, title, modified, json.dumps([f"file://{cwd.replace(' ', '%20')}"]),
             status, parent, 1 if parent else 0, int(not_fully_idle), int(killed), kind),
        )  # fmt: skip
        db.commit()
        db.close()
        (self.root / "conversations").mkdir(exist_ok=True)
        steps = sqlite3.connect(self.root / "conversations" / f"{cid}.db")
        steps.execute("PRAGMA journal_mode=WAL")
        steps.execute("CREATE TABLE steps (idx integer, step_type integer, status integer)")
        steps.execute("INSERT INTO steps VALUES (0, 14, 3), (1, 132, ?)", (newest_step,))
        steps.commit()
        steps.close()

    def transcript(self, cid: str, steps: list[dict[str, object]]) -> None:
        path = transcript_path(self.root, cid)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            for i, step in enumerate(steps):
                fh.write(json.dumps({"step_index": i, "status": "DONE", **step}) + "\n")

    def run(self, pid: int, cwd: str, cid: str = "", argv: tuple[str, ...] = ()) -> None:
        self.running.append(Process(pid, NOW - 600, cwd, cid, argv))

    def agent(self) -> AntigravityCLI:
        return AntigravityCLI(root=self.root, find=lambda presence: list(self.running))


def prompt(text: str, at: str = "2026-12-09T07:58:00Z") -> dict[str, object]:
    return {
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "created_at": at,
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x",
    }


def reply(text: str = "", calls: list[tuple[str, dict[str, object]]] = ()) -> dict[str, object]:  # type: ignore[assignment]
    step: dict[str, object] = {
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "created_at": "2026-12-09T07:58:30Z",
        "model": "gemini-4-neon-high",
        "input_tokens": 9000,
        "cache_read_tokens": 1000,
        "output_tokens": 200,
    }
    if text:
        step["content"] = text
    if calls:
        step["tool_calls"] = [{"name": n, "args": a} for n, a in calls]
    return step


def result(content: str = "Command exited with code 0.") -> dict[str, object]:
    return {
        "source": "MODEL",
        "type": "GENERIC",
        "created_at": "2026-12-09T07:58:40Z",
        # as agy writes them: when it ran, then what happened
        "content": f"Created At: 07:58:40Z\nCompleted At: 07:58:41Z\n{content}",
    }


@pytest.fixture
def agy(tmp_path: Path) -> FakeAgy:
    return FakeAgy(tmp_path / "antigravity-cli")


def test_a_running_session_with_what_it_has_done(agy: FakeAgy) -> None:
    agy.conversation(A, "Fix the parser", "/work/my repo", RUNNING)
    agy.transcript(A, [
        prompt("fix the failing parser test"),
        reply(calls=[("read_file", {"Path": "/work/my repo/parse.py"})]),
        result("Showing lines 1-10"),
        reply(calls=[("edit_file", {"Path": "/work/my repo/parse.py", "Replacement": "x"})]),
        result("Made 1 replacement"),
        reply(calls=[("run_command", {"CommandLine": "pytest"})]),
        result("Command exited with code 1."),
        reply("Fixed: the parser now handles empty lines."),
    ])  # fmt: skip
    agy.run(41, "/elsewhere", A)
    (s,) = agy.agent().sessions(NOW)
    assert (s.key, s.pid, s.status, s.title) == (
        f"antigravity:{A}",
        41,
        Status.BUSY,
        "Fix the parser",
    )
    assert s.cwd == "/work/my repo"  # the conversation's folder, decoded
    a = s.activity
    assert a is not None
    assert a.model == "gemini-4-neon-high"
    assert a.last_prompt == "fix the failing parser test"
    assert dict(a.tools) == {"read_file": 1, "edit_file": 1, "run_command": 1}
    assert list(a.files) == ["/work/my repo/parse.py"]
    assert a.errors == 1
    assert any(e.kind == "error" and "run_command" in e.text for e in a.recent)
    assert (a.tokens.input, a.tokens.cache_read, a.tokens.output) == (36000, 4000, 800)
    assert a.context_tokens == 10000
    assert a.context_window == 0  # agy doesn't say; the card guesses 1M for Gemini
    assert a.turn_durations_ms == [30_000]
    assert a.recent[-1].text == "Fixed: the parser now handles empty lines."
    assert a.last_action == "said: Fixed: the parser now handles empty lines."
    assert a.last_response_at >= a.last_prompt_at > 0


def test_states(agy: FakeAgy) -> None:
    agy.conversation(A, "idle", "/w", IDLE)
    agy.conversation(B, "watching", "/w", IDLE, not_fully_idle=True)
    agy.run(1, "/w", A)
    agy.run(2, "/w", B)
    agy.run(3, "/fresh")  # nothing typed yet: no conversation
    by_pid = {s.pid: s for s in agy.agent().sessions(NOW)}
    assert by_pid[1].status is Status.IDLE
    assert by_pid[2].status is Status.WATCHING  # a command it started is still running
    assert (by_pid[3].status, by_pid[3].cwd, by_pid[3].key) == (
        Status.NEW,
        "/fresh",
        "antigravity:3",
    )


@pytest.mark.parametrize(
    ("tool", "args", "reason", "on"),
    [
        ("run_command", {"CommandLine": "curl -I https://example.com"}, WaitReason.PERMISSION,
         "run_command: curl -I https://example.com"),
        ("ask_question", {"questions": [{"question": "Which part?"}]}, WaitReason.QUESTION,
         "asked: Which part?"),
    ],
)  # fmt: skip
def test_waiting_for_you(
    agy: FakeAgy, tool: str, args: dict[str, object], reason: WaitReason, on: str
) -> None:
    agy.conversation(A, "t", "/w", RUNNING, newest_step=store.STEP_WAITING)
    agy.transcript(A, [prompt("go"), reply(calls=[(tool, args)])])
    agy.run(1, "/w", A)
    (s,) = agy.agent().sessions(NOW)
    assert (s.status, s.waiting_for) == (Status.WAITING, reason)
    assert s.activity is not None
    assert s.activity.waiting_on == on


def test_a_call_still_running_is_not_waiting(agy: FakeAgy) -> None:
    agy.conversation(A, "t", "/w", RUNNING, newest_step=2)
    agy.transcript(A, [prompt("go"), reply(calls=[("run_command", {"CommandLine": "sleep 3"})])])
    agy.run(1, "/w", A)
    (s,) = agy.agent().sessions(NOW)
    assert s.status is Status.BUSY


def test_reading_never_changes_agys_folder(agy: FakeAgy) -> None:
    agy.conversation(A, "t", "/w", RUNNING, newest_step=store.STEP_WAITING)
    agy.transcript(A, [prompt("go"), reply(calls=[("run_command", {"CommandLine": "x"})])])
    agy.run(1, "/w", A)

    def listing() -> dict[str, tuple[int, int]]:
        return {
            str(p.relative_to(agy.root)): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in agy.root.rglob("*")
        }

    before = listing()
    agent = agy.agent()
    agent.sessions(NOW)
    agent.recent(10)
    assert listing() == before  # no -wal or -shm files, no new times


def test_recent_conversations_to_resume(agy: FakeAgy) -> None:
    agy.conversation(A, "older", "/w/a", modified="2026-12-08 10:00:00+00:00")
    agy.conversation(B, "newer", "/w/b", modified="2026-12-09 07:00:00+00:00")
    agy.conversation("cccccccc-2222-4333-8444-555555555555", "sub-agent", "/w", parent=A)
    agent = agy.agent()
    recent = agent.recent(10)
    assert [(c.title, c.cwd) for c in recent] == [("newer", "/w/b"), ("older", "/w/a")]
    assert agent.resume_command(recent[0]) == ["agy", "--conversation", B]
    assert agent.start_command("/w") == ["agy"]


def test_the_adapter_meets_the_contract(agy: FakeAgy, tmp_path: Path) -> None:
    agy.conversation(A, "t", "/w", RUNNING)
    agy.run(1, "/w", A)
    agy.run(2, "/w")
    assert check_agent(agy.agent(), NOW) == []
    missing = AntigravityCLI(root=tmp_path / "missing", find=lambda presence: [])
    assert not missing.available()
    assert check_agent(missing, NOW) == []


def test_finding_agy_processes_with_lsof() -> None:
    presence = Path("/home/me/.gemini/antigravity-cli/presence")
    calls: list[list[str]] = []

    def run(args: object) -> str:
        calls.append(list(args))  # type: ignore[call-overload]
        if args[0] == "ps":  # type: ignore[index]
            return "\n".join([
                "  41     1 ttys001   01:02:03 /usr/local/bin/agy --mode plan",
                "  42    41 ttys001      00:05 agy",  # one of agy's own helpers
                "  43     1 ttys002 1-00:00:00 agy",
                "  44     1 ttys003      00:01 claude",
                "  45     1 ??           00:01 /usr/local/bin/agy usage --json",  # no terminal
                "  46     1 ttys004      00:01 agy usage",  # a one-off command
                "  47     1 ttys004      00:01 agy -p hello",  # and a --print run
                "  48     1 ttys004      00:01 agy models",
            ])  # fmt: skip
        return "\n".join([
            "p41", "fcwd", "n/work/a", "f12", f"n{presence}/{A}.lock",
            "p43", "fcwd", "n/work/b", "f7", "n/dev/ttys001",
        ])  # fmt: skip

    found = processes.find(presence, run=run, proc=Path("/nonexistent"))
    assert [(p.pid, p.cwd, p.conversation_id) for p in found] == [
        (43, "/work/b", ""),
        (41, "/work/a", A),
    ]
    assert calls[1][:4] == ["lsof", "-a", "-p", "41,43"]


def test_no_agy_running_means_no_lsof() -> None:
    calls: list[str] = []

    def run(args: object) -> str:
        calls.append(args[0])  # type: ignore[index]
        return "  44     1 ttys001   00:01 claude\n  45     1 ??   00:01 agy usage\n"

    assert processes.find(Path("/p"), run=run, proc=Path("/nonexistent")) == []
    assert calls == ["ps"]


def test_sub_agents_still_working_keep_their_session_busy(agy: FakeAgy) -> None:
    agy.conversation(A, "Review the UI", "/w", IDLE, not_fully_idle=True)
    for n in range(3):
        agy.conversation(f"{n}{B[1:]}", "", "/w", RUNNING, parent=A)
    agy.conversation(f"9{B[1:]}", "", "/w", IDLE, parent=A)  # this one has finished
    agy.transcript(A, [prompt("review the ui"), reply("Starting three researchers.")])
    agy.run(1, "/w", A)
    (s,) = agy.agent().sessions(NOW)
    assert s.status is Status.BUSY
    assert s.activity is not None
    assert (s.activity.agents_running, s.activity.background_agents) == (3, 3)
    assert {row.agent_id for row in s.activity.subagents} == {f"{n}{B[1:]}" for n in range(3)}
    assert all(row.background for row in s.activity.subagents)


def test_stopped_sessions_leave_no_busy_sub_agents(agy: FakeAgy) -> None:
    agy.conversation(A, "Review the UI", "/w", IDLE)  # quit mid-task: nothing left running
    agy.conversation(B, "", "/w", RUNNING, parent=A)  # its sub-agent's row never caught up
    agy.run(1, "/w", A)
    (s,) = agy.agent().sessions(NOW)
    assert s.status is Status.IDLE
    assert s.activity is not None
    assert s.activity.agents_running == 0


def test_a_sub_agent_waiting_for_you_makes_its_session_wait(agy: FakeAgy) -> None:
    agy.conversation(A, "Review the UI", "/w", IDLE, not_fully_idle=True)
    agy.conversation(B, "", "/w", RUNNING, parent=A, kind="research",
                     newest_step=store.STEP_WAITING)  # fmt: skip
    agy.transcript(A, [prompt("review the ui"), reply("Starting a researcher.")])
    agy.transcript(
        B, [prompt("research"), reply(calls=[("run_command", {"CommandLine": "npm i"})])]
    )
    agy.run(1, "/w", A)
    (s,) = agy.agent().sessions(NOW)
    assert (s.status, s.waiting_for) == (Status.WAITING, WaitReason.PERMISSION)
    assert s.activity is not None
    assert s.activity.waiting_on == "research · run_command: npm i"
    [row] = s.activity.subagents
    assert (row.agent_id, row.kind, row.description, row.tool_calls) == (
        B,
        "research",
        "research",
        1,
    )


def test_finding_agy_processes_on_linux(tmp_path: Path) -> None:
    proc, presence = tmp_path / "proc", tmp_path / "agy" / "presence"
    presence.mkdir(parents=True)
    (presence / f"{A}.lock").touch()
    for pid, cwd, files in [(41, "/work/a", [f"{presence}/{A}.lock"]), (43, "/work/b", [])]:
        fds = proc / str(pid) / "fd"
        fds.mkdir(parents=True)
        (proc / str(pid) / "cwd").symlink_to(cwd)
        (fds / "0").symlink_to("/dev/pts/1")
        for n, target in enumerate(files, 3):
            (fds / str(n)).symlink_to(target)

    def run(args: object) -> str:
        assert args[0] == "ps"  # type: ignore[index]  # no lsof where /proc says it all
        return "  41     1 pts/1   01:00 agy\n  43     1 pts/2   00:30 agy -r x\n"

    found = processes.find(presence, run=run, proc=proc)
    assert [(p.pid, p.cwd, p.conversation_id) for p in found] == [
        (41, "/work/a", A),
        (43, "/work/b", ""),
    ]


def usage_json(gemini_5h: float = 0.7, gemini_week: float = 0.92, other: float = 1.0) -> str:
    def bucket(window: str, remaining: float, reset: str = "") -> dict[str, object]:
        return {"window": window, "remaining_fraction": remaining, "reset_time": reset}

    return json.dumps({"command": {"data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            bucket("weekly", gemini_week, "2026-12-16T11:55:20Z"),
            bucket("5h", gemini_5h, "2026-12-09T16:55:20Z"),
        ]},
        {"name": "Claude and GPT models",
         "buckets": [bucket("weekly", other), bucket("5h", other)]},
    ]}}})  # fmt: skip


def test_usage_windows_from_agy() -> None:
    five_hours, week = (
        parse_timestamp("2026-12-09T16:55:20Z"),
        parse_timestamp("2026-12-16T11:55:20Z"),
    )
    assert usage.parse(usage_json()) == [
        {"label": "5h", "used_percent": 30.0, "resets_at": five_hours},
        {"label": "week", "used_percent": 8.0, "resets_at": week},
    ]  # groups you haven't used are left out
    labels = [w["label"] for w in usage.parse(usage_json(other=0.5))]
    assert labels == ["gemini 5h", "gemini week", "claude/gpt 5h", "claude/gpt week"]
    alerts = usage.parse(usage_json(), include_hidden=True)
    assert [(w["alert_label"], w["visible"]) for w in alerts] == [
        ("gemini 5h", True),
        ("gemini week", True),
        ("claude/gpt 5h", False),
        ("claude/gpt week", False),
    ]
    assert usage.parse("not json") == []
    assert [w["label"] for w in usage.parse(usage_json(1.0, 1.0))] == ["5h", "week"]


def test_usage_is_asked_for_only_while_agy_runs_and_at_most_every_5_minutes(agy: FakeAgy) -> None:
    asked: list[float] = []

    def run() -> str:
        asked.append(time.time())
        return usage_json()

    agent = AntigravityCLI(root=agy.root, find=lambda presence: list(agy.running), run_usage=run)
    agent.sessions(NOW)
    assert agent.usage_limits(NOW) is None
    assert asked == []  # agy isn't running: nothing to ask

    agy.run(1, "/w")
    agent.sessions(NOW)
    assert agent.usage_limits(NOW) is None  # asked in the background
    agent._usage.wait()
    limits = agent.usage_limits(time.time())
    assert limits is not None
    assert [(w.label, w.used_percent) for w in limits.windows] == [("5h", 30.0), ("week", 8.0)]
    assert len(asked) == 1  # fresh: not asked again
    agent._usage.wait()
    assert len(asked) == 1
    agent.usage_limits(time.time() + usage.REFRESH_SECONDS)  # five minutes on
    agent._usage.wait()
    assert len(asked) == 2


def test_no_usage_commands_never_runs_agy_usage(agy: FakeAgy) -> None:
    def run() -> str:
        raise AssertionError("ran agy usage")

    agy.run(1, "/w")
    options = AgentOptions(usage_commands=False)
    agent = AntigravityCLI(
        options, root=agy.root, find=lambda presence: list(agy.running), run_usage=run
    )
    agent.sessions(NOW)
    assert agent.usage_limits(NOW) is None
    agent._usage.wait()


def test_a_failed_answer_keeps_the_last_good_one(agy: FakeAgy) -> None:
    answers = [usage_json(), ""]
    agy.run(1, "/w")
    agent = AntigravityCLI(root=agy.root, find=lambda presence: list(agy.running),
                           run_usage=lambda: answers.pop(0))  # fmt: skip
    agent.sessions(NOW)
    agent.usage_limits(NOW)
    agent._usage.wait()
    agent.usage_limits(time.time() + usage.REFRESH_SECONDS)
    agent._usage.wait()
    limits = agent.usage_limits(time.time())
    assert limits is not None
    assert limits.windows[0].used_percent == 30.0


def test_include_exited_returns_recent_finished_conversations(agy: FakeAgy) -> None:
    agy.conversation(A, "Still running", "/w/a", RUNNING, modified="2027-01-15 07:59:00+00:00")
    agy.conversation(B, "Finished earlier", "/w/b", IDLE, modified="2027-01-15 07:00:00+00:00")
    agy.conversation(
        "cccccccc-2222-4333-8444-555555555555",
        "Sub-agent",
        "/w/b",
        IDLE,
        modified="2027-01-15 07:30:00+00:00",
        parent=B,
    )
    agy.run(1, "/w/a", A)
    agent = AntigravityCLI(
        AgentOptions(include_exited=True),
        root=agy.root,
        find=lambda presence: list(agy.running),
    )
    found = {s.session_id: s for s in agent.sessions(NOW)}
    assert set(found) == {A, B}
    assert found[A].status is Status.BUSY
    assert found[A].alive
    assert found[B].status is Status.EXITED
    assert not found[B].alive


def test_summaries_keeps_last_good_cache_on_sqlite_read_error(
    agy: FakeAgy, monkeypatch: pytest.MonkeyPatch
) -> None:
    agy.conversation(A, "Cached title", "/w", RUNNING)
    agy.run(1, "/w", A)
    agent = agy.agent()
    (first,) = agent.sessions(NOW)
    assert first.title == "Cached title"

    # Simulate a checkpoint race where copying fails after stamp changed
    monkeypatch.setattr(store, "stamp", lambda db: (999, 999))
    monkeypatch.setattr(store, "try_summaries", lambda root: None)
    (second,) = agent.sessions(NOW + 2)
    assert second.title == "Cached title"


def test_available_returns_false_on_permission_error(
    agy: FakeAgy, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(self: Path) -> bool:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "is_file", denied)
    assert agy.agent().available() is False


def test_a_note_from_you_is_not_a_tool_result() -> None:
    t = Transcript(Path("unused"))
    for record in (
        prompt("go"),
        reply(calls=[("run_command", {"CommandLine": "make test"})]),
        {**result("Command exited with code 2"), "source": "USER_EXPLICIT"},  # yours
    ):
        t._ingest(record)
    assert t.waiting_tool == "run_command"  # still running
    assert t.activity.errors == 0
    t._ingest(result("Command exited with code 2"))
    assert t.waiting_tool == ""
    assert t.activity.errors == 1


def test_a_session_looks_the_same_from_one_look_to_the_next(agy: FakeAgy) -> None:
    # ps gives whole seconds, so each look works out a slightly different start time
    agy.conversation(A, "Fix the parser", "/w", IDLE)
    starts = iter([NOW - 600.2, NOW - 599.6, NOW - 600.9])
    agent = AntigravityCLI(
        root=agy.root, find=lambda presence: [Process(41, next(starts), "/w", A)]
    )
    first = agent.sessions(NOW)
    assert agent.sessions(NOW + 2) == first  # nothing new: no redraw
    assert agent.sessions(NOW + 4) == first
    # the same pid for a process that started later is another session
    agent = AntigravityCLI(root=agy.root, find=lambda presence: [Process(41, NOW, "/w", A)])
    agent._reader._started = {41: NOW - 600}
    assert agent.sessions(NOW)[0].started_at == NOW


def test_closing_asks_for_the_agy_process_by_name_and_start(agy: FakeAgy) -> None:
    agy.conversation(A, "Fix the parser", "/w", IDLE)
    ended: list[tuple[int, str, float]] = []

    def end(pid: int, *, program: str, started_at: float) -> str | None:
        ended.append((pid, program, started_at))
        return None

    agent = AntigravityCLI(
        root=agy.root, find=lambda presence: [Process(41, NOW - 600, "/w", A)], end=end
    )
    [s] = agent.sessions(NOW)
    assert agent.close(s) is None
    assert ended == [(41, "agy", NOW - 600)]


def test_a_session_started_before_agy_updated_itself_is_marked(agy: FakeAgy) -> None:
    agy.conversation(A, "One", "/w")
    agy.run(10, "/w", A)  # started ten minutes ago
    asked: list[float] = []

    def replaced(program: str, started_at: float) -> bool:
        asked.append(started_at)
        return program == "agy"

    agent = AntigravityCLI(
        root=agy.root, find=lambda presence: list(agy.running), was_replaced=replaced
    )
    [s] = agent.sessions(NOW)
    assert s.update == "newer"
    agent.sessions(NOW)
    assert asked == [NOW - 600]  # looked up once, not every refresh


# ── starting on a model ─────────────────────────────────────────────────────
def test_agys_models_are_found_in_the_background(tmp_path: Path) -> None:
    printed = "Fetching available models...\nmodel-x-high\tModel X (High)\nmodel-y\tModel Y\n"
    asked: list[int] = []
    answer = threading.Event()

    def run() -> str:
        asked.append(1)
        answer.wait(5)  # agy takes a while
        return printed

    agent = AntigravityCLI(root=tmp_path, run_models=run)
    assert agent.models() == []  # not found yet: asked in the background
    answer.set()
    agent._models.wait()
    assert [(m.id, m.label) for m in agent.models()] == [
        ("model-x-high", "Model X (High)"),
        ("model-y", "Model Y"),
    ]
    agent._models.wait()
    assert asked == [1]  # kept, not asked again
    assert agent.start_with("/w", model="model-y") == ["agy", "--model=model-y"]
    assert agent.start_with("/w", name="ignored") == ["agy"]


def test_a_failed_agy_models_keeps_what_it_had() -> None:
    found = models.ModelList(run=lambda: "")
    found.get()
    found.wait()
    assert found.get() == []
    assert models.parse("error: not signed in\n") == []


@pytest.mark.parametrize(
    ("argv", "read_only"),
    [
        (("agy", "--mode=plan", "--prompt-interactive=review this"), True),
        (("/usr/local/bin/agy", "--mode", "plan"), True),
        (("agy", "--mode=plan", "--mode=edit"), False),  # the last one given wins
        (("agy", "--prompt-interactive=--mode=plan"), False),  # in the prompt, not a flag
        # argv comes from `ps`, split at spaces: the prompt's words are no options
        (("agy", "--mode=plan", "--prompt-interactive=switch", "--mode", "edit"), True),
        (("agy", "--mode=plan", "-i", "try", "--mode=edit"), True),
        (("agy",), False),
    ],
)
def test_plan_mode_is_read_from_how_agy_was_started(argv: tuple[str, ...], read_only: bool) -> None:
    assert processes.read_only(argv) is read_only


def test_restart_brings_a_plan_mode_session_back_in_plan_mode(agy: FakeAgy) -> None:
    agy.conversation(A, "review", "/w", IDLE)
    agy.run(41, "/w", A, argv=("agy", "--mode=plan", "--prompt-interactive=review this"))
    agy.run(42, "/w", B)
    agy.conversation(B, "edit", "/w", IDLE)
    agent = agy.agent()
    by_id = {s.session_id: s for s in agent.sessions(NOW)}
    assert by_id[A].read_only
    assert not by_id[B].read_only
    assert agent.restart_command(by_id[A]) == ["agy", "--conversation", A, "--mode=plan"]
    assert agent.restart_command(by_id[B]) == ["agy", "--conversation", B]


@pytest.mark.parametrize(
    "argv",
    [
        ("agy", "--prompt-interactive=explain", "-p", "and", "--help"),
        ("agy", "--mode=plan", "-i", "usage", "--print", "stats"),
    ],
)
def test_a_prompt_with_flag_like_words_is_still_a_session(argv: tuple[str, ...]) -> None:
    assert processes.is_session(argv)


def test_an_agy_whose_open_files_couldnt_be_read_isnt_taken_for_a_new_one(agy: FakeAgy) -> None:
    agy.running.append(Process(41, NOW - 600, "", "", read=False))
    agent = agy.agent()
    [s] = agent.sessions(NOW)
    assert s.status is Status.OTHER
    assert agent.restart_command(s) is None


def test_restart_resumes_a_conversation_whose_summary_isnt_written_yet(agy: FakeAgy) -> None:
    agy.run(41, "/w", A)  # its lock, but no summary row yet: it looks new
    agent = agy.agent()
    [s] = agent.sessions(NOW)
    assert s.status is Status.NEW
    assert agent.restart_command(s) == ["agy", "--conversation", A]


def test_a_failing_usage_command_isnt_run_on_every_refresh() -> None:
    calls: list[float] = []

    def run() -> str:
        calls.append(time.time())
        return ""  # logged out, offline: no answer

    reader = usage.UsageReader(run=run)
    now = time.time()
    for i in range(5):  # refreshes every 2s
        reader.limits("antigravity", "Antigravity CLI", now + 2 * i, agy_running=True)
        reader.wait()
    assert len(calls) == 1
    later = now + usage.REFRESH_SECONDS + 1
    reader.limits("antigravity", "Antigravity CLI", later, agy_running=True)
    reader.wait()
    assert len(calls) == 2
