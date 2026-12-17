"""The Codex CLI adapter, against rollout files written by hand.

Shapes follow what Codex CLI 0.175 writes; texts and ids are made up.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from caseback.agents import locked
from caseback.agents.base import AgentOptions
from caseback.agents.codex import CodexCLI
from caseback.agents.codex import sessions as codex_sessions
from caseback.agents.codex.agent import installed_version, listed_models
from caseback.agents.codex.rollout import Rollout, escalation, scripted_commands, summarize
from caseback.agents.contract import check_agent
from caseback.agents.locked import Found, Process
from caseback.model import Conversation, Status, WaitReason

from conftest import NOW, iso

A = "01a25f4b-0000-7000-8000-00000000000a"
B = "01a25f4b-0000-7000-8000-00000000000b"
SUB = "01a25f4b-0000-7000-8000-0000000000c1"


def line(kind: str, payload: dict[str, Any], at: float = NOW - 60) -> dict[str, Any]:
    return {"timestamp": iso(at), "type": kind, "payload": payload}


def meta(cid: str, cwd: str = "/work/app", **extra: Any) -> dict[str, Any]:
    payload = {
        "id": cid, "session_id": cid, "timestamp": iso(NOW - 600), "cwd": cwd,
        "originator": "codex-tui", "cli_version": "0.175.0", "source": "cli",
        "git": {"branch": "main"}, **extra,
    }  # fmt: skip
    return line("session_meta", payload, NOW - 600)


def turn_started(at: float = NOW - 50) -> dict[str, Any]:
    return line("event_msg", {"type": "task_started", "started_at": int(at),
                              "model_context_window": 475000}, at)  # fmt: skip


def turn_context(policy: str = "on-request") -> dict[str, Any]:
    return line("turn_context", {"model": "gpt-6.2-sol", "approval_policy": policy})


def asked(text: str, at: float = NOW - 50) -> dict[str, Any]:
    item = {"type": "UserMessage", "content": [{"type": "text", "text": text}]}
    return line("event_msg", {"type": "item_completed", "item": item}, at)


def said(text: str, at: float = NOW - 40, phase: str = "") -> dict[str, Any]:
    item = {"type": "AgentMessage", "content": [{"type": "Text", "text": text}]}
    if phase:
        item["phase"] = phase
    return line("event_msg", {"type": "item_completed", "item": item}, at)


def script(
    call_id: str, *commands: str, escalate: str = "", at: float = NOW - 30
) -> dict[str, Any]:
    calls = []
    for c in commands:
        extra = f',sandbox_permissions:"require_escalated",justification:{json.dumps(escalate)}'
        calls.append(f"tools.exec_command({{cmd:{json.dumps(c)}{extra if escalate else ''}}})")
    source = f"text(await Promise.allSettled([{','.join(calls)}]))"
    payload = {"type": "custom_tool_call", "call_id": call_id, "name": "exec", "input": source}
    return line("response_item", payload, at)


def output(call_id: str, at: float = NOW - 20) -> dict[str, Any]:
    payload = {"type": "custom_tool_call_output", "call_id": call_id, "output": "Script completed"}
    return line("response_item", payload, at)


def ran(command: str, code: int = 0, at: float = NOW - 25) -> dict[str, Any]:
    item = {"type": "CommandExecution", "command": ["/bin/zsh", "-lc", command],
            "status": "completed" if code == 0 else "failed", "exit_code": code}  # fmt: skip
    return line("event_msg", {"type": "item_completed", "item": item}, at)


def tokens(at: float = NOW - 15, used: float = 12.0) -> dict[str, Any]:
    info = {
        "total_token_usage": {"input_tokens": 9000, "cached_input_tokens": 6000,
                              "output_tokens": 300},
        "last_token_usage": {"input_tokens": 4000, "cached_input_tokens": 3000,
                             "output_tokens": 100},
        "model_context_window": 475000,
    }  # fmt: skip
    limits = {
        "primary": {"used_percent": used, "window_minutes": 300, "resets_at": int(NOW + 3600)},
        "secondary": {"used_percent": 3.0, "window_minutes": 10080, "resets_at": int(NOW + 86400)},
        "plan_type": "plus",
    }
    return line("event_msg", {"type": "token_count", "info": info, "rate_limits": limits}, at)


def turn_done(at: float = NOW - 10) -> dict[str, Any]:
    return line("event_msg", {"type": "task_complete", "duration_ms": 40000,
                              "completed_at": int(at)}, at)  # fmt: skip


class FakeCodex:
    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "sessions" / "2027" / "01" / "15").mkdir(parents=True)
        (root / "thread-writer-locks").mkdir()
        self.running: list[Process] = []
        self.hosts: list[Process] = []

    def rollout(self, cid: str, records: list[dict[str, Any]], day: str = "2027/01/15") -> Path:
        folder = self.root / "sessions" / day
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2027-01-15T08-00-00-{cid}.jsonl"
        with path.open("a") as fh:
            for r in records:
                fh.write(json.dumps(r) + "\n")
        return path

    def name(self, cid: str, name: str) -> None:
        with (self.root / "session_index.jsonl").open("a") as fh:
            fh.write(json.dumps({"id": cid, "thread_name": name, "updated_at": "x"}) + "\n")

    def run(
        self, pid: int, *held: str, cwd: str = "/work/app", argv: Sequence[str] = ("codex",)
    ) -> None:
        self.running.append(
            Process(pid, NOW - 600, cwd, held[0] if held else "", tuple(argv), tuple(held))
        )

    def agent(self, **options: bool) -> CodexCLI:
        return CodexCLI(
            AgentOptions(**options), root=self.root,
            find=lambda lock_dir: Found(list(self.running), list(self.hosts)),
        )  # fmt: skip


@pytest.fixture
def codex(tmp_path: Path) -> FakeCodex:
    return FakeCodex(tmp_path / "codex")


def one(codex: FakeCodex) -> Any:
    [s] = codex.agent().sessions(NOW)
    return s


# ── sessions ────────────────────────────────────────────────────────────────
def test_an_idle_session_and_what_it_did(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), turn_started(), turn_context(), asked("fix the parser"),
                      script("c1", "pytest -q"), ran("pytest -q"), output("c1"),
                      said("All green."), tokens(), turn_done()])  # fmt: skip
    codex.name(A, "Fix parser")
    codex.run(41, A)
    s = one(codex)
    assert (s.agent, s.session_id, s.pid, s.cwd) == ("codex", A, 41, "/work/app")
    assert (s.status, s.title, s.version) == (Status.IDLE, "Fix parser", "0.175.0")
    a = s.activity
    assert (a.model, a.git_branch, a.context_window) == ("gpt-6.2-sol", "main", 475000)
    assert (a.tokens.input, a.tokens.cache_read, a.tokens.output) == (3000, 6000, 300)
    assert a.context_tokens == 4000
    assert a.tools["shell"] == 1
    assert a.last_prompt == "fix the parser"
    assert a.last_action == "said: All green."
    assert a.turn_durations_ms == [40000]
    assert a.permission_mode == ""  # Codex's default: ask before leaving the sandbox


def test_its_reply_is_its_final_answer_not_what_it_said_on_the_way(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), turn_started(), asked("why is it slow?"),
                      said("I'll profile it first.", phase="commentary"),
                      said("The N+1 query in list_orders.", NOW - 30, phase="final_answer"),
                      turn_done()])  # fmt: skip
    codex.run(41, A)
    a = one(codex).activity
    assert (a.last_response, a.last_error) == ("The N+1 query in list_orders.", "")
    assert a.last_action == "said: The N+1 query in list_orders."
    assert a.last_response_at == NOW - 30


def test_a_stopped_turn_has_no_reply_and_says_so(codex: FakeCodex) -> None:
    # as when you decline a command it asked to run, or press Esc
    stopped = line("event_msg", {"type": "turn_aborted", "reason": "interrupted"}, NOW - 20)
    codex.rollout(A, [meta(A), turn_started(), asked("make a file"),
                      said("I'll create it.", phase="commentary"), stopped])  # fmt: skip
    codex.run(41, A)
    a = one(codex).activity
    assert a.last_response == ""
    assert a.last_error == "its turn was stopped before it replied"
    codex.rollout(A, [turn_started(NOW - 5)])  # asked again: no longer stopped
    a = one(codex).activity
    assert a.last_error == ""


def test_a_turn_under_way_is_busy_with_the_call_it_is_on(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), turn_started(), turn_context(), asked("run the tests"),
                      script("c1", "npm test", "npm run lint")])  # fmt: skip
    codex.run(41, A)
    s = one(codex)
    assert s.status is Status.BUSY
    assert s.activity.last_action == "exec: npm test · npm run lint"
    assert s.title == "run the tests"  # until Codex names it


def test_a_call_asking_to_leave_the_sandbox_waits_for_your_approval(codex: FakeCodex) -> None:
    path = codex.rollout(A, [meta(A), turn_started(), turn_context(), asked("ping it"),
                             script("c1", "curl -sI https://example.com",
                                    escalate="Network access to check the site")])  # fmt: skip
    codex.run(41, A)
    agent = codex.agent()
    [s] = agent.sessions(NOW)
    assert (s.status, s.waiting_for) == (Status.WAITING, WaitReason.PERMISSION)
    assert s.activity is not None
    assert s.activity.waiting_on == "exec: curl -sI https://example.com"
    with path.open("a") as fh:  # approved: its output follows within a second
        fh.write(json.dumps(output("c1")) + "\n")
    [s] = agent.sessions(NOW)
    assert s.status is Status.BUSY


def exec_script(call_id: str, source: str) -> dict[str, Any]:
    call = script(call_id)
    call["payload"]["input"] = source
    return call


def test_unrelated_progress_does_not_answer_a_sandbox_request(codex: FakeCodex) -> None:
    batch = exec_script(
        "batch",
        'tools.exec_command({cmd:"make test"});'
        'tools.exec_command({cmd:"make deploy",sandbox_permissions:"require_escalated"})',
    )
    codex.rollout(A, [
        meta(A), turn_started(), turn_context(), batch, script("other", "pwd"),
        ran("make test"), ran("pwd"), output("other"), said("Still working", phase="commentary"),
    ])  # fmt: skip
    codex.run(41, A)
    s = one(codex)
    assert s.status is Status.WAITING
    assert s.activity is not None
    assert s.activity.waiting_on == "exec: make deploy"


def test_concurrent_requests_are_retired_individually(tmp_path: Path) -> None:
    reader = Rollout(tmp_path / "turn.jsonl")

    def feed(*records: dict[str, Any]) -> str:
        reader.feed(json.dumps(row).encode() for row in records)
        return reader.asking

    assert feed(turn_started(), script("one", "a", "b", escalate="check")) == "exec: a"
    assert feed(script("two", "c", escalate="check")) == "exec: c"
    assert feed(ran("a"), tokens()) == "exec: c"
    assert feed(output("two")) == "exec: b"
    assert feed(ran("b")) == ""
    assert feed(script("three", "d", escalate="check")) == "exec: d"
    assert feed(line("event_msg", {"type": "turn_aborted"}), turn_started()) == ""


def test_identical_commands_need_a_matching_call_id(tmp_path: Path) -> None:
    reader = Rollout(tmp_path / "turn.jsonl")
    finished = ran("make")
    records = [turn_started(), script("one", "make", escalate="check"),
               script("two", "make"), finished]  # fmt: skip
    reader.feed(json.dumps(row).encode() for row in records)
    assert reader.asking == "exec: make"
    finished["payload"]["item"]["call_id"] = "two"
    reader.feed([json.dumps(finished).encode()])
    assert reader.asking == "exec: make"
    finished["payload"]["item"]["call_id"] = "one"
    reader.feed([json.dumps(finished).encode()])
    assert not reader.asking


def test_a_script_id_alone_cannot_answer_a_different_command(tmp_path: Path) -> None:
    reader = Rollout(tmp_path / "turn.jsonl")
    finished = ran("make test")
    finished["payload"]["item"]["call_id"] = "batch"
    records = [turn_started(), script("batch", "publish", escalate="check"), finished]
    reader.feed(json.dumps(row).encode() for row in records)
    assert reader.asking == "exec: publish"


def test_matching_direct_calls_are_counted_once_without_guessing_approval(tmp_path: Path) -> None:
    reader = Rollout(tmp_path / "turn.jsonl")
    call = {
        "type": "function_call",
        "name": "shell",
        "arguments": json.dumps({"command": ["make"], "with_escalated_permissions": True}),
    }
    records = [
        turn_started(),
        line("response_item", dict(call, call_id="one")),
        line("response_item", dict(call, call_id="two")),
        ran("make"),
        ran("make"),
    ]
    reader.feed(json.dumps(row).encode() for row in records)
    assert reader.asking == "shell: make"
    assert reader.activity.tools["shell"] == 2
    reader.feed(json.dumps(output(cid)).encode() for cid in ("one", "two"))
    assert not reader.asking


def test_saved_shell_wrapper_is_only_a_request_when_invoked(tmp_path: Path) -> None:
    reader = Rollout(tmp_path / "turn.jsonl")
    save = (
        "store('run',`async (cmd) => tools.exec_command({cmd,"
        'sandbox_permissions:"require_escalated"})`)'
    )
    invoke = 'await eval(load("run"))("make publish")'

    def feed(*records: dict[str, Any]) -> str:
        reader.feed(json.dumps(row).encode() for row in records)
        return reader.asking

    assert not feed(turn_started(), exec_script("one", save))
    assert not feed(output("one"), exec_script("two", "// " + invoke))
    assert not feed(output("two"), exec_script("three", "text(" + json.dumps(invoke) + ")"))
    assert feed(exec_script("four", invoke), ran("other")) == "exec: shell command"
    assert not feed(output("four"))
    assert not feed(exec_script("five", "store('run',`async () => 1`);" + invoke))
    assert feed(exec_script("six", save + ";" + invoke))
    assert not feed(
        turn_done(), turn_started(), turn_context("never"), exec_script("seven", invoke)
    )


def test_when_codex_never_asks_an_escalating_call_is_just_running(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), turn_started(), turn_context("never"),
                      script("c1", "make deploy", escalate="deploy")])  # fmt: skip
    codex.run(41, A)
    assert one(codex).status is Status.BUSY


def test_failed_commands_and_patched_files(codex: FakeCodex) -> None:
    patch = (
        "*** Begin Patch\n*** Update File: src/app.py\n@@\n-a\n+b\n"
        "*** Add File: new.py\n+x\n*** End Patch"
    )
    call = {"type": "custom_tool_call", "call_id": "p1", "name": "apply_patch", "input": patch}
    codex.rollout(A, [meta(A), turn_started(), ran("rg TODO src", code=1),
                      line("response_item", call)])  # fmt: skip
    codex.run(41, A)
    a = one(codex).activity
    assert a.errors == 1
    assert list(a.files) == ["src/app.py", "new.py"]
    assert a.tools["apply_patch"] == 1


def test_older_rollouts_with_plain_messages_still_read(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), turn_started(),
                      line("event_msg", {"type": "user_message", "message": "hello"}),
                      line("event_msg", {"type": "agent_message", "message": "hi"}),
                      line("event_msg", {"type": "turn_aborted"})])  # fmt: skip
    codex.run(41, A)
    s = one(codex)
    assert (s.status, s.activity.last_prompt) == (Status.IDLE, "hello")
    assert s.activity.last_action == "stopped"


def test_odd_lines_are_skipped(codex: FakeCodex) -> None:
    path = codex.rollout(A, [meta(A), turn_started()])
    with path.open("a") as fh:
        fh.write("not json\n[1, 2]\n" + json.dumps({"type": "event_msg", "payload": 3}) + "\n")
        fh.write(json.dumps(line("event_msg", {"type": "item_completed", "item": "x"})) + "\n")
    codex.run(41, A)
    assert one(codex).status is Status.BUSY


def test_a_session_with_no_conversation_yet_is_new(codex: FakeCodex) -> None:
    codex.run(41, A)  # holds its lock, but has written nothing yet
    codex.run(42)  # no lock at all
    sessions = codex.agent().sessions(NOW)
    assert [s.status for s in sessions] == [Status.NEW, Status.NEW]
    assert [s.session_id for s in sessions] == [A, ""]


# ── sub-agents ──────────────────────────────────────────────────────────────
def sub_meta() -> dict[str, Any]:
    spawn = {"thread_spawn": {"parent_thread_id": A, "depth": 1, "agent_nickname": "scout"}}
    return meta(SUB, source={"subagent": spawn}, thread_source="subagent")


def test_a_sub_agent_still_working_keeps_its_session_busy(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), turn_started(), turn_done()])
    codex.rollout(SUB, [sub_meta(), turn_started(), script("s1", "rg parser")])
    codex.run(41, SUB, A)  # the process holds both locks, the sub-agent's first
    s = one(codex)
    assert s.session_id == A  # the session is the parent
    assert s.status is Status.BUSY
    assert (s.activity.agents_running, s.activity.background_agents) == (1, 1)


def test_subagent_rows_follow_each_child_and_use_its_assigned_task(codex: FakeCodex) -> None:
    spawn = line(
        "event_msg",
        {
            "type": "collab_agent_spawn_end",
            "new_thread_id": SUB,
            "new_agent_role": "explorer",
            "prompt": "Trace the parser",
        },
    )
    codex.rollout(A, [meta(A), turn_started(), spawn, turn_done()])
    codex.rollout(
        SUB,
        [
            sub_meta(),
            asked("Inherited parent prompt"),
            turn_started(),
            turn_context(),
            ran("rg parser"),
            tokens(),
        ],
    )
    codex.rollout(B, [meta(B, parent_thread_id=A), turn_started()])
    codex.run(41, A, SUB, B)
    agent = codex.agent()
    [session] = agent.sessions(NOW)
    assert session.activity is not None
    rows = {row.agent_id: row for row in session.activity.subagents}
    child = rows[SUB]
    assert (child.kind, child.description, child.model) == (
        "explorer",
        "Trace the parser",
        "gpt-6.2-sol",
    )
    assert child.background
    assert (child.tool_calls, child.started_at) == (1, NOW - 50)
    assert rows[B].description == ""
    codex.rollout(SUB, [turn_done()])
    [session] = agent.sessions(NOW + 5)
    assert session.activity is not None
    assert [row.agent_id for row in session.activity.subagents] == [B]


def test_a_sub_agent_waiting_for_approval_makes_its_session_wait(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), turn_started(), turn_context()])
    codex.rollout(SUB, [sub_meta(), turn_started(), turn_context(),
                        script("s1", "curl x", escalate="network")])  # fmt: skip
    codex.run(41, A, SUB)
    s = one(codex)
    assert s.status is Status.WAITING
    assert s.activity.waiting_on == "sub-agent · exec: curl x"


# ── Codex's background server ───────────────────────────────────────────────
def test_sessions_hosted_by_codexs_server_are_matched_to_their_terminals(
    codex: FakeCodex,
) -> None:
    codex.rollout(A, [meta(A, cwd="/work/app"), turn_started()])
    codex.rollout(B, [meta(B, cwd="/work/other")])
    codex.hosts = [Process(9, NOW - 900, "/", A, ("codex", "app-server"), (A, B))]
    codex.run(41, argv=("codex", "resume", B), cwd="/somewhere")  # says which
    codex.run(42, cwd="/work/app")  # the only conversation in its folder
    by_pid = {s.pid: (s.session_id, s.status) for s in codex.agent().sessions(NOW)}
    assert by_pid == {41: (B, Status.IDLE), 42: (A, Status.BUSY)}


def test_two_terminals_in_one_folder_arent_guessed(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A, cwd="/work/app")])
    codex.hosts = [Process(9, NOW - 900, "/", A, ("codex", "app-server"), (A,))]
    codex.run(41, cwd="/work/app")
    codex.run(42, cwd="/work/app")
    assert {s.session_id for s in codex.agent().sessions(NOW)} == {""}


# ── limits, history, exited ─────────────────────────────────────────────────
def test_plan_limits_come_from_the_newest_token_count(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), turn_started(), tokens(used=40.0), turn_done()])
    agent = codex.agent()
    limits = agent.usage_limits(NOW)  # no session running: read from the newest rollout
    assert limits is not None
    assert [(w.label, w.used_percent) for w in limits.windows] == [("5h", 40.0), ("week", 3.0)]
    assert limits.windows[0].resets_at == int(NOW + 3600)
    codex.run(41, A)
    agent.sessions(NOW)
    assert agent.usage_limits(NOW) is not None


def test_no_limits_without_any_rollout(codex: FakeCodex) -> None:
    assert codex.agent().usage_limits(NOW) is None


def test_recent_conversations_leave_out_sub_agents_and_exec_runs(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), asked("first ask")], day="2027/01/14")
    codex.rollout(B, [meta(B, cwd="/work/b")])
    codex.rollout(SUB, [sub_meta()])
    codex.rollout("01a25f4b-0000-7000-8000-0000000000e1",
                  [meta("01a25f4b-0000-7000-8000-0000000000e1", source="exec")])  # fmt: skip
    codex.name(B, "Tidy up")
    agent = codex.agent()
    found = agent.recent(10)
    assert {(c.session_id, c.title) for c in found} == {(A, "first ask"), (B, "Tidy up")}
    assert agent.resume_command(found[0]) == ["codex", "resume", found[0].session_id]
    assert agent.resume_command(Conversation("codex", "--last", "", "/", 0)) is None
    assert agent.start_command("/w") == ["codex"]


def test_exited_sessions_are_listed_when_asked(codex: FakeCodex) -> None:
    path = codex.rollout(A, [meta(A), asked("old one"), turn_done()])
    os.utime(path, (NOW - 60, NOW - 60))
    stale = codex.rollout(B, [meta(B)], day="2027/01/10")
    os.utime(stale, (NOW - 5 * 86400, NOW - 5 * 86400))  # over a day ago: left out
    [s] = codex.agent(include_exited=True).sessions(NOW)
    assert (s.status, s.alive, s.title) == (Status.EXITED, False, "old one")


def test_the_adapter_passes_the_contract_check(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), turn_started(), tokens()])
    codex.run(41, A)
    assert check_agent(codex.agent(), NOW) == []


def test_closing_ends_the_codex_process(codex: FakeCodex) -> None:
    codex.run(41, A)
    asked_to: list[tuple[int, str]] = []
    agent = CodexCLI(
        root=codex.root, find=lambda d: Found(list(codex.running), []),
        end=lambda pid, program, started_at: asked_to.append((pid, program)),
    )  # fmt: skip
    [s] = agent.sessions(NOW)
    assert agent.close(s) is None
    assert asked_to == [(41, "codex")]


# ── pieces ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("argv", "session"),
    [(["codex"], True), (["codex", "resume", A], True), (["codex", "fork", "--last"], True),
     (["codex", "fix the bug"], True), (["codex", "-m", "x"], True),
     (["codex", "exec", "hi"], False), (["codex", "app-server", "--listen", "unix://"], False),
     (["codex", "--version"], False), (["codex", "login"], False)],
)  # fmt: skip
def test_which_codex_processes_are_sessions(argv: list[str], session: bool) -> None:
    assert codex_sessions.is_session(argv) is session


def test_commands_are_read_from_codexs_exec_scripts() -> None:
    source = 'const jobs=[1]; await tools.exec_command({cmd:"git status --short", yield_time_ms:9})'
    assert scripted_commands(source) == ["git status --short"]
    assert scripted_commands('tools.exec_command({cmd:"say \\"hi\\""})') == ['say "hi"']
    assert summarize("exec", "console.log(1)\nmore") == "exec: console.log(1)"
    assert summarize("shell", {"command": ["bash", "-lc", "ls  -a"]}) == "shell: ls -a"
    assert summarize("view_image", {"path": "a.png"}) == "view_image: a.png"
    assert summarize("x", 3) == "x"


@pytest.mark.parametrize(
    ("layout", "found"),
    [
        ("Caskroom/codex/0.175.0/bin/codex", "0.175.0"),
        ("Caskroom/codex/latest/bin/codex", ""),
        ("packages/standalone/releases/0.176.1-aarch64-apple-darwin/bin/codex", "0.176.1"),
        ("lib/node_modules/@openai/codex/vendor/aarch64/bin/codex", "0.170.0"),
        ("bin/codex", ""),
    ],
)
def test_the_installed_version_is_read_from_how_codex_was_installed(
    tmp_path: Path, layout: str, found: str
) -> None:
    program = tmp_path / layout
    program.parent.mkdir(parents=True)
    program.write_text("")
    package = tmp_path / "lib/node_modules/@openai/codex/package.json"
    package.parent.mkdir(parents=True, exist_ok=True)
    package.write_text(json.dumps({"name": "@openai/codex", "version": "0.170.0"}))
    assert installed_version(program) == found
    assert installed_version(None) == ""


def test_a_session_on_an_older_codex_says_which_is_installed(
    codex: FakeCodex, tmp_path: Path
) -> None:
    codex.rollout(A, [meta(A)])
    codex.run(41, A)
    program = tmp_path / "Caskroom/codex/0.176.0/bin/codex"
    replaced_since_start = [True]
    agent = CodexCLI(
        root=codex.root, find=lambda d: Found(list(codex.running), []),
        program=lambda name: program,
        was_replaced=lambda name, started_at: replaced_since_start[0],
    )  # fmt: skip
    [s] = agent.sessions(NOW)
    assert s.update == "0.176.0"
    # restarted since: its file still names the Codex that began it, but it runs the new one
    replaced_since_start[0] = False
    [s] = agent.sessions(NOW)
    assert s.update == ""


def test_a_conversation_resumed_by_a_newer_codex_keeps_its_identity(codex: FakeCodex) -> None:
    again = meta(A, cwd="/work/app")
    again["payload"].update(cli_version="0.176.0", git={"branch": "next"}, id=B)
    codex.rollout(A, [meta(A), asked("first"), again])
    codex.run(41, A)
    s = one(codex)
    assert (s.session_id, s.version, s.activity.git_branch) == (A, "0.176.0", "next")


def test_a_held_internal_thread_isnt_taken_for_the_session(codex: FakeCodex) -> None:
    internal = "01a25f4b-0000-7000-8000-0000000000f1"
    codex.rollout(internal, [meta(internal, source={"internal": "guardian"})])
    codex.rollout(A, [meta(A)])
    codex.run(41, internal, A)
    assert one(codex).session_id == A


def test_lock_holders_are_found_with_lsof(tmp_path: Path) -> None:
    locks = tmp_path / "thread-writer-locks"
    ps = (
        "  41     1 ttys003 05:00 /opt/homebrew/bin/codex\n"
        "  42    41 ttys003 04:59 /opt/homebrew/bin/codex sandbox helper\n"
        "   9     1 ??      10:00 codex app-server --listen unix://\n"
        "  50     1 ttys004 01:00 codex exec hi\n"
    )
    lsof = (
        f"p41\nfcwd\nn/work/app\nf12\nn{locks}/{A}.lock\nf13\nn{locks}/{SUB}.lock\n"
        f"f14\nn/elsewhere/{B}.lock\n"
        f"p9\nfcwd\nn/\nf20\nn{locks}/{B}.lock\n"
    )

    def run(args: Sequence[str]) -> str:
        return ps if args[0] == "ps" else lsof

    found = locked.find(
        locks, command="codex", is_session=codex_sessions.is_session, run=run,
        proc=tmp_path / "no-proc", hosts=codex_sessions.is_server,
    )  # fmt: skip
    [session] = found.sessions
    assert (session.pid, session.cwd, session.held) == (41, "/work/app", (A, SUB))
    [host] = found.hosts
    assert (host.pid, host.held) == (9, (B,))


def test_rollouts_reset_when_rewritten(tmp_path: Path) -> None:
    path = tmp_path / "r.jsonl"
    path.write_text(json.dumps(meta(A)) + "\n" + json.dumps(asked("one")) + "\n")
    r = Rollout(path)
    r.update(NOW)
    path.write_text(json.dumps(meta(A)) + "\n")
    r.update(NOW)
    assert r.activity.last_prompt == ""


# ── found in review ─────────────────────────────────────────────────────────
def test_an_approved_command_stops_looking_like_it_waits(codex: FakeCodex) -> None:
    """The command may finish before its enclosing script returns."""
    path = codex.rollout(A, [meta(A), turn_started(), turn_context(),
                             script("c1", "make deploy", escalate="deploy")])  # fmt: skip
    usage = line("token_usage_record", {"thread_id": A})
    with path.open("a") as fh:  # what Codex writes as the call is made: still asking
        fh.write(json.dumps(usage) + "\n" + json.dumps(tokens()) + "\n")
    codex.run(41, A)
    agent = codex.agent()
    assert agent.sessions(NOW)[0].status is Status.WAITING
    with path.open("a") as fh:  # approved: the command runs and finishes
        fh.write(json.dumps(ran("make deploy")) + "\n")
    [s] = agent.sessions(NOW)
    assert s.status is Status.BUSY  # its script's output may come later
    assert s.activity is not None
    assert s.activity.last_action == "exec: make deploy"


def test_a_fork_isnt_taken_for_the_conversation_it_came_from(codex: FakeCodex) -> None:
    fork = "01a25f4b-0000-7000-8000-0000000000d1"
    codex.rollout(A, [meta(A, cwd="/work/app")])
    codex.rollout(fork, [meta(fork, cwd="/work/app")])
    codex.hosts = [Process(9, NOW - 900, "/", A, ("codex", "app-server"), (A, fork))]
    codex.run(41, argv=("codex", "fork", A), cwd="/work/app")
    [s] = codex.agent().sessions(NOW)
    assert s.session_id == ""  # not its source, nor a guess: R can't resume the wrong one
    assert s.status is Status.OTHER


def test_a_fork_isnt_matched_to_another_conversation_in_its_folder(codex: FakeCodex) -> None:
    other = "01a25f4b-0000-7000-8000-0000000000d2"
    codex.rollout(A, [meta(A, cwd="/work/app")])
    codex.rollout(other, [meta(other, cwd="/work/app")])  # unrelated; the fork's isn't seen yet
    codex.hosts = [Process(9, NOW - 900, "/", A, ("codex", "app-server"), (A, other))]
    codex.run(41, argv=("codex", "fork", A), cwd="/work/app")
    [s] = codex.agent().sessions(NOW)
    assert s.session_id == ""


def test_past_conversations_come_by_last_activity_not_by_start(codex: FakeCodex) -> None:
    old = codex.rollout(A, [meta(A), asked("begun long ago")], day="2027/01/01")
    new = codex.rollout(B, [meta(B), asked("begun today")])
    os.utime(new, (NOW - 3600, NOW - 3600))
    os.utime(old, (NOW - 60, NOW - 60))  # picked up again a minute ago
    agent = codex.agent(include_exited=True)
    assert [c.session_id for c in agent.recent(1)] == [A]
    assert [s.session_id for s in agent.sessions(NOW)] == [A, B]


def compress(path: Path) -> Path:
    """As Codex does to a rollout left alone for a week: `.jsonl.zst`, the original gone,
    its times kept."""
    zstd = pytest.importorskip("compression.zstd")  # Python 3.14+
    packed = path.with_name(path.name + ".zst")
    packed.write_bytes(zstd.compress(path.read_bytes()))
    st = path.stat()
    os.utime(packed, (st.st_atime, st.st_mtime))
    path.unlink()
    return packed


def test_past_conversations_codex_has_compressed_are_listed(codex: FakeCodex) -> None:
    old = codex.rollout(A, [meta(A, cwd="/work/old"), asked("tidy the release notes")])
    os.utime(old, (NOW - 9 * 86400, NOW - 9 * 86400))
    compress(old)
    codex.rollout(B, [meta(B), asked("begun today")])
    found = {c.session_id: c for c in codex.agent().recent(10)}
    assert set(found) == {A, B}
    assert (found[A].title, found[A].cwd) == ("tidy the release notes", "/work/old")
    assert found[A].last_active == pytest.approx(NOW - 9 * 86400)


def test_a_rollout_both_compressed_and_not_is_listed_once(codex: FakeCodex) -> None:
    plain = codex.rollout(A, [meta(A), asked("tidy the release notes")])
    kept = plain.read_bytes()
    compress(plain)
    plain.write_bytes(kept)  # being resumed: Codex writes it back before removing the other
    assert [c.session_id for c in codex.agent().recent(10)] == [A]


def test_without_zstd_compressed_rollouts_are_left_out(
    codex: FakeCodex, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback.agents.codex import rollout

    monkeypatch.setattr(rollout, "_zstd", None)
    path = codex.rollout(A, [meta(A), asked("tidy the release notes")])
    path.rename(path.with_name(path.name + ".zst"))  # unreadable here, whatever it holds
    codex.rollout(B, [meta(B), asked("begun today")])
    assert [c.session_id for c in codex.agent().recent(10)] == [B]
    assert rollout.read_meta(path.with_name(path.name + ".zst")) == rollout.Meta()


# ── which conversation a session is on, and restarting it ───────────────────
SERVER = Process(9, NOW - 900, "/", "", ("codex", "app-server", "--listen", "unix://"), ())


def serving(codex: FakeCodex, *held: str) -> None:
    codex.hosts = [replace(SERVER, held=held)]


@pytest.mark.parametrize(
    ("argv", "verb", "target", "session"),
    [
        (["codex"], "", "", True),
        (["codex", "fix the failing test"], "", "", True),
        (["codex", "-m", "gpt-6.2-sol", "fork", A], "fork", A, True),
        (["codex", "--model=gpt-6.2-sol", "resume", A], "resume", A, True),
        (["codex", "--env", A, "resume", "--last"], "resume", "", True),
        (["codex", "-m", "gpt-6.2-sol", "exec", "make test"], "exec", "make test", False),
        (["codex", "-c", "x=1", "app-server", "--listen", "unix://"], "app-server", "", False),
        (["codex", "resume", "--help"], "resume", "", False),
        (["codex", "--", "exec this plan"], "", "", True),
    ],
)
def test_a_codex_command_line_is_read_past_its_options(
    argv: list[str], verb: str, target: str, session: bool
) -> None:
    found = codex_sessions.invocation(argv)
    assert (found.verb, found.target) == (verb, target)
    assert codex_sessions.is_session(argv) is session
    assert codex_sessions.is_server(argv) is (verb == "app-server")


def test_a_fork_with_options_isnt_matched_by_folder(codex: FakeCodex) -> None:
    codex.rollout(B, [meta(B, cwd="/work/app")])  # unrelated
    serving(codex, A, B)
    codex.run(41, argv=("codex", "-m", "gpt-6.2-sol", "fork", A), cwd="/work/app")
    assert one(codex).status is Status.OTHER


def test_a_resume_its_server_doesnt_hold_isnt_matched_by_folder(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A, cwd="/work/app")])
    serving(codex, A)
    codex.run(41, argv=("codex", "resume", B), cwd="/work/app")
    s = one(codex)
    assert (s.session_id, s.status) == ("", Status.OTHER)


def test_a_remote_resume_isnt_matched_to_a_conversation_here(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A, cwd="/work/app")])
    serving(codex, A)  # this machine's server holds a conversation with that id
    codex.run(41, argv=("codex", "--remote=unix:///tmp/other.sock", "resume", A))
    agent = codex.agent()
    [s] = agent.sessions(NOW)
    assert (s.session_id, s.status) == ("", Status.OTHER)
    assert agent.restart_command(s) is None


def test_an_mcp_tools_own_sandbox_argument_isnt_asking_you(codex: FakeCodex) -> None:
    call = {"type": "function_call", "call_id": "m1", "name": "mcp__deploy__run",
            "arguments": json.dumps({"sandbox_permissions": "require_escalated"})}  # fmt: skip
    codex.rollout(A, [meta(A), turn_started(), turn_context(), line("response_item", call)])
    codex.run(41, A)
    assert one(codex).status is Status.BUSY


def test_a_session_in_another_folder_isnt_matched_by_its_own(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A, cwd="/work/app")])
    serving(codex, A)
    codex.run(41, argv=("codex", "-C", "/work/other"), cwd="/work/app")
    assert one(codex).status is Status.OTHER


def test_no_folder_match_while_a_conversation_has_no_file_yet(codex: FakeCodex) -> None:
    """The one without a file may be this session's own, just begun."""
    codex.rollout(A, [meta(A, cwd="/work/app")])
    serving(codex, A, B)
    codex.run(41, cwd="/work/app")
    assert one(codex).status is Status.OTHER


def restart_of(agent: CodexCLI, now: float = NOW) -> tuple[list[str] | None, str]:
    [s] = agent.sessions(now)
    return agent.restart_command(s), agent.restart_refused(s)


def test_restart_resumes_only_a_conversation_caseback_is_sure_of(codex: FakeCodex) -> None:
    # holds its conversation's lock: certain
    codex.rollout(A, [meta(A), asked("hello"), said("hi")])
    codex.run(41, A)
    assert restart_of(codex.agent()) == (["codex", "resume", A], "")
    codex.rollout(A, [turn_context()])  # it has been on a model: it comes back on it
    assert restart_of(codex.agent()) == (["codex", "resume", A, "--model=gpt-6.2-sol"], "")
    odd = line("turn_context", {"model": "--yolo", "approval_policy": "on-request"})
    codex.rollout(A, [odd])  # not a model id: left out
    assert restart_of(codex.agent()) == (["codex", "resume", A], "")


def test_restart_starts_afresh_a_codex_not_yet_asked_anything(codex: FakeCodex) -> None:
    codex.run(41, A)  # its lock, but no file until your first prompt
    agent = codex.agent()
    assert agent.sessions(NOW)[0].status is Status.NEW
    assert restart_of(agent) == (["codex"], "")


def test_restart_resumes_a_conversation_resumed_by_id(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A, cwd="/work/app")])
    serving(codex, A)
    codex.run(41, argv=("codex", "resume", A), cwd="/work/app")
    assert restart_of(codex.agent()) == (["codex", "resume", A], "")


def test_restart_wont_act_on_a_guess(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A, cwd="/work/app")])
    serving(codex, A)
    codex.run(41, cwd="/work/app")
    agent = codex.agent()
    assert agent.sessions(NOW)[0].session_id == A  # shown, as a good guess
    command, why = restart_of(agent)
    assert command is None
    assert "only guess" in why


@pytest.mark.parametrize("case", ["fork", "child first", "remote"])
def test_restart_wont_act_when_the_conversation_isnt_known(codex: FakeCodex, case: str) -> None:
    if case == "fork":
        codex.rollout(B, [meta(B)])
        serving(codex, B)
        codex.run(41, argv=("codex", "fork", A))
    elif case == "child first":  # a sub-agent's file read before its parent's is written
        codex.rollout(SUB, [sub_meta()])
        codex.run(41, A, SUB)
    else:  # its conversations are on another machine's server
        codex.run(41, argv=("codex", "--remote", "ws://box:8080"))
    command, why = restart_of(codex.agent())
    assert command is None
    assert "doesn't know which conversation" in why


def test_a_server_hosted_session_counts_its_sub_agents(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), turn_started(), asked("split the work"), turn_done()])
    codex.rollout(SUB, [sub_meta(), turn_started()])
    serving(codex, A, SUB)
    codex.run(41, argv=("codex", "resume", A))
    s = one(codex)
    assert s.session_id == A
    assert s.activity.agents_running == 1
    assert s.status is Status.BUSY


def test_a_conversation_its_server_holds_isnt_shown_as_exited(codex: FakeCodex) -> None:
    path = codex.rollout(A, [meta(A), asked("in the editor")])
    os.utime(path, (NOW - 60, NOW - 60))
    assert [s.session_id for s in codex.agent(include_exited=True).sessions(NOW)] == [A]
    serving(codex, A)  # held for something caseback can't see, such as an editor
    assert codex.agent(include_exited=True).sessions(NOW) == []


# ── more found in review ─────────────────────────────────────────────────────
def test_text_inside_a_command_or_patch_isnt_taken_for_asking(codex: FakeCodex) -> None:
    patch = 'tools.apply_patch("+ sandbox_permissions:\\"require_escalated\\"")'
    commented = '// don\'t ask\ntools.exec_command({cmd:"ls"}) // it\'s "require_escalated"'
    for source in ('tools.exec_command({cmd:"rg require_escalated src"})', patch, commented):
        assert escalation("exec", source) is None
    asking = (
        'tools.exec_command({cmd:"curl x",'
        'sandbox_permissions:"require_escalated",justification:"May I?"})'
    )
    assert escalation("exec", asking) == "May I?"
    shell = {"command": ["ls"], "sandbox_permissions": "require_escalated"}
    assert escalation("shell", shell) == ""
    assert escalation("shell", {"command": ["ls"], "with_escalated_permissions": False}) is None
    # another tool's argument of the same name isn't Codex asking you
    assert escalation("mcp__deploy__run", shell) is None
    other = 'tools.deploy({sandbox_permissions:"require_escalated"});tools.exec_command({cmd:"ls"})'
    assert escalation("exec", other) is None
    call = {"type": "custom_tool_call", "call_id": "c1", "name": "exec",
            "input": 'tools.exec_command({cmd:"rg require_escalated src"})'}  # fmt: skip
    codex.rollout(A, [meta(A), turn_started(), turn_context(), line("response_item", call)])
    codex.run(41, A)
    assert one(codex).status is Status.BUSY


def test_the_newest_limits_win_whichever_file_has_them(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), tokens(at=NOW - 600, used=14.0)])
    report = tokens(at=NOW - 30, used=83.0)
    report["payload"]["rate_limits"]["plan_type"] = "pro"
    other = codex.rollout(B, [meta(B), report])  # `codex exec`, say
    os.utime(other, (NOW - 30, NOW - 30))
    codex.run(41, A)
    agent = codex.agent()
    agent.sessions(NOW)
    limits = agent.usage_limits(NOW)
    assert limits is not None
    assert limits.plan == "Pro"
    assert limits.windows[0].used_percent == 83.0


def test_limits_for_another_allowance_arent_taken_for_codexs(codex: FakeCodex) -> None:
    other = tokens(used=99.0)
    other["payload"]["rate_limits"]["limit_id"] = "codex_bengalfox"
    codex.rollout(A, [meta(A), tokens(at=NOW - 60, used=12.0), other])
    codex.run(41, A)
    agent = codex.agent()
    agent.sessions(NOW)
    limits = agent.usage_limits(NOW)
    assert limits is not None
    assert limits.plan == "Plus"
    assert limits.windows[0].used_percent == 12.0


def test_a_moved_rollout_is_found_again(codex: FakeCodex) -> None:
    path = codex.rollout(A, [meta(A), asked("first")])
    codex.run(41, A)
    agent = codex.agent()
    agent.sessions(NOW)
    moved = codex.root / "sessions/2027/01/16" / path.name
    moved.parent.mkdir(parents=True)
    path.rename(moved)
    with moved.open("a") as fh:
        fh.write(json.dumps(turn_started()) + "\n")
    assert agent.sessions(NOW)[0].status is Status.BUSY


def test_a_record_of_an_unknown_shape_doesnt_lose_the_next(codex: FakeCodex) -> None:
    odd = line("event_msg", {"type": ["not", "a", "name"]})
    codex.rollout(A, [meta(A), odd, turn_started()])
    codex.run(41, A)
    assert one(codex).status is Status.BUSY


def test_a_direct_shell_call_is_counted_once(codex: FakeCodex) -> None:
    call = {"type": "function_call", "call_id": "c1", "name": "shell",
            "arguments": json.dumps({"command": ["bash", "-lc", "make"]})}  # fmt: skip
    out = {"type": "function_call_output", "call_id": "c1", "output": "Exit code: 2"}
    codex.rollout(A, [meta(A), turn_started(), line("response_item", call), ran("make", code=2),
                      line("response_item", out), turn_done()])  # fmt: skip
    codex.run(41, A)
    a = one(codex).activity
    assert (a.tools["shell"], a.errors) == (1, 1)


def test_more_than_one_conversation_shows_the_newest_as_a_guess(codex: FakeCodex) -> None:
    """After /new, say, if Codex kept the old conversation's lock."""
    old = codex.rollout(A, [meta(A), asked("the old one")])
    new = codex.rollout(B, [meta(B), asked("the new one")])
    os.utime(old, (NOW - 3600, NOW - 3600))
    os.utime(new, (NOW - 60, NOW - 60))
    codex.run(41, A, B)
    agent = codex.agent()
    [s] = agent.sessions(NOW)
    assert s.activity is not None
    assert (s.session_id, s.status, s.activity.last_prompt) == (B, Status.IDLE, "the new one")
    command, why = restart_of(agent)
    assert command is None
    assert "only guess" in why


def test_a_held_conversation_with_another_not_yet_written_is_a_guess(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), asked("the old one")])
    codex.run(41, A, B)  # B: just begun, no file yet
    agent = codex.agent()
    assert agent.sessions(NOW)[0].session_id == A
    assert restart_of(agent)[0] is None


def test_no_update_mark_where_r_wont_restart(codex: FakeCodex, tmp_path: Path) -> None:
    codex.rollout(A, [meta(A, cwd="/work/app")])
    serving(codex, A)
    codex.run(41, cwd="/work/app")  # matched by folder: a guess
    agent = CodexCLI(
        root=codex.root, find=lambda d: Found(list(codex.running), list(codex.hosts)),
        program=lambda name: tmp_path / "Caskroom/codex/0.176.0/bin/codex",
        was_replaced=lambda name, started_at: True,
    )  # fmt: skip
    [s] = agent.sessions(NOW)
    assert (s.session_id, s.update) == (A, "")


# ── starting on a model ─────────────────────────────────────────────────────
def test_the_models_codex_lists_are_offered_best_first(tmp_path: Path) -> None:
    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps({"models": [
        {"slug": "model-b", "priority": 2, "visibility": "list", "description": "Deep."},
        {"slug": "hidden", "priority": 0, "visibility": "hide"},
        {"slug": "model-a", "priority": 1, "visibility": "list", "description": "Fast."},
        {"priority": 3, "visibility": "list"},
    ]}))  # fmt: skip
    assert [(m.id, m.detail) for m in listed_models(cache)] == [
        ("model-a", "Fast."),
        ("model-b", "Deep."),
    ]
    cache.write_text("not json")
    assert listed_models(cache) == []
    assert listed_models(tmp_path / "missing.json") == []


def test_a_new_codex_session_starts_on_the_model_asked(codex: FakeCodex) -> None:
    agent = codex.agent()
    assert agent.chooses_model
    assert not agent.names_sessions
    assert agent.start_with("/w", model="gpt-6.2-sol") == ["codex", "--model=gpt-6.2-sol"]
    assert agent.start_with("/w") == ["codex"]


def test_a_server_a_session_started_itself_holds_its_conversation(codex: FakeCodex) -> None:
    """Seen on a real machine: `codex` starts the background server as its own child, and
    the server, not the session, holds the conversation's lock."""
    codex.rollout(A, [meta(A, cwd="/work/app"), asked("review the site")])
    codex.rollout(SUB, [sub_meta()])
    server = replace(SERVER, held=(A, SUB), parent=41)
    helper = replace(SERVER, pid=10, argv=("codex", "app-server", "daemon"), parent=41)
    codex.hosts = [server, helper]
    codex.run(41, argv=("codex", "--model=gpt-6.2-sol"), cwd="/elsewhere")
    agent = codex.agent()
    [s] = agent.sessions(NOW)
    assert s.session_id == A  # its folder didn't need to match
    assert restart_of(agent) == (["codex", "resume", A], "")


@pytest.mark.parametrize("case", ["two sessions", "two conversations", "not written yet"])
def test_a_servers_parent_isnt_enough_when_it_could_be_anothers(
    codex: FakeCodex, case: str
) -> None:
    codex.rollout(A, [meta(A, cwd="/work/app")])
    held: tuple[str, ...] = (A,)
    if case == "two conversations":
        codex.rollout(B, [meta(B, cwd="/work/other")])
        held = (A, B)
    elif case == "not written yet":
        held = (A, B)
    codex.hosts = [replace(SERVER, held=held, parent=41)]
    codex.run(41, cwd="/work/elsewhere")
    if case == "two sessions":  # the other may be using its server
        codex.run(42, cwd="/work/elsewhere")
    agent = codex.agent()
    first = next(s for s in agent.sessions(NOW) if s.pid == 41)
    assert agent.restart_command(first) is None
    assert agent.restart_refused(first)


@pytest.mark.parametrize(
    ("argv", "read_only"),
    [
        (["codex", "--sandbox=read-only", "--", "review this"], True),
        (["codex", "-s", "read-only", "resume", A], True),
        (["codex", "--sandbox", "workspace-write"], False),
        (["codex", "--", "--sandbox=read-only"], False),  # the prompt, not a flag
    ],
)
def test_a_read_only_sandbox_is_read_from_the_command_line(
    argv: list[str], read_only: bool
) -> None:
    assert codex_sessions.invocation(argv).read_only is read_only


def test_restart_keeps_a_read_only_sandbox(codex: FakeCodex) -> None:
    codex.rollout(A, [meta(A), asked("review this"), said("looks fine"), turn_context()])
    codex.run(41, A, argv=("codex", "--sandbox=read-only", "--", "review this"))
    assert restart_of(codex.agent()) == (
        ["codex", "resume", A, "--model=gpt-6.2-sol", "--sandbox=read-only"],
        "",
    )


def test_restart_starts_a_fresh_read_only_codex_read_only(codex: FakeCodex) -> None:
    codex.run(41, A, argv=("codex", "-s", "read-only"))
    assert restart_of(codex.agent()) == (["codex", "--sandbox=read-only"], "")


def test_a_codex_whose_open_files_couldnt_be_read_isnt_taken_for_a_new_one(
    codex: FakeCodex,
) -> None:
    # lsof failed or timed out: no lock seen, but it may hold one; R mustn't start it afresh
    codex.rollout(A, [meta(A), asked("hello"), said("hi")])
    codex.running.append(Process(41, NOW - 600, "", "", ("codex",), read=False))
    agent = codex.agent()
    [s] = agent.sessions(NOW)
    assert s.status is Status.OTHER
    assert agent.restart_command(s) is None


def test_locks_that_couldnt_be_read_are_said_so() -> None:
    def run(args: Sequence[str]) -> str:
        if args[0] == "ps":
            return "  41     1 ttys001   01:00 codex\n"
        return ""  # lsof failed

    found = locked.find(
        Path("/locks"), command="codex", is_session=codex_sessions.is_session, run=run,
        proc=Path("/no-proc"),
    )  # fmt: skip
    [p] = found.sessions
    assert not p.read


def test_a_codex_read_only_by_its_config_is_restarted_read_only(codex: FakeCodex) -> None:
    # `-c sandbox_mode=read-only` or a profile: not in its argv, but in what it records
    context = line(
        "turn_context",
        {"model": "gpt-6.2-sol", "approval_policy": "on-request",
         "sandbox_policy": {"type": "read-only"}},
    )  # fmt: skip
    codex.rollout(A, [meta(A), asked("look"), said("ok"), context])
    codex.run(41, A, argv=("codex", "-c", "sandbox_mode=read-only"))
    command, _ = restart_of(codex.agent())
    assert command is not None
    assert command[-1] == "--sandbox=read-only"


def test_new_report_without_a_valid_plan_clears_the_old_label(codex: FakeCodex) -> None:
    report = tokens(at=NOW - 5, used=20)
    report["payload"]["rate_limits"]["plan_type"] = "bad\x1b[0m"
    codex.rollout(A, [meta(A), tokens(at=NOW - 30), report])
    codex.run(41, A)
    agent = codex.agent()
    agent.sessions(NOW)
    limits = agent.usage_limits(NOW)
    assert limits is not None
    assert limits.plan == ""
    assert limits.windows[0].used_percent == 20
