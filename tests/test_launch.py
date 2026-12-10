"""Starting sessions: past conversations, the choices offered, and the picker."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from caseback.agents.base import AgentOptions
from caseback.agents.claude import history
from caseback.agents.claude.agent import ClaudeCode
from caseback.launch import Launcher
from caseback.model import Conversation, ModelOption
from caseback.ui import tmux as tmux_module
from caseback.ui.live import Picker

from conftest import FakeClaude, write_jsonl

IDS = [f"{n:08x}-0000-4000-8000-000000000000" for n in range(1, 6)]


def conversation(fake: FakeClaude, n: int, cwd: Path, records: list[dict[str, object]]) -> Path:
    path = fake.transcript(str(cwd), IDS[n], records)
    os.utime(path, (time.time() - 60 * (10 - n),) * 2)  # later n: more recent
    return path


def started(cwd: Path, entrypoint: str = "cli") -> dict[str, object]:
    return {"type": "user", "cwd": str(cwd), "entrypoint": entrypoint, "message": {}}


@pytest.fixture
def work(tmp_path: Path) -> Path:
    for name in ("alpha", "beta"):
        (tmp_path / "work" / name).mkdir(parents=True)
    return tmp_path / "work"


def test_past_conversations_newest_first_named_as_you_named_them(
    fake_claude: FakeClaude, work: Path
) -> None:
    conversation(fake_claude, 1, work / "alpha", [
        started(work / "alpha"), {"type": "ai-title", "aiTitle": "Fix the build"},
    ])  # fmt: skip
    conversation(fake_claude, 2, work / "beta", [
        started(work / "beta"), {"type": "ai-title", "aiTitle": "Draft"},
        {"type": "custom-title", "customTitle": "Release notes"},
    ])  # fmt: skip
    conversation(fake_claude, 3, work / "beta", [
        started(work / "beta"), {"type": "last-prompt", "lastPrompt": "why  is\nCI red"},
    ])  # fmt: skip
    found = history.recent(fake_claude.root / "projects", 10)
    assert [c.title for c in found] == ["why is CI red", "Release notes", "Fix the build"]
    assert found[1].cwd == str(work / "beta")
    assert found[1].key == f"claude:{IDS[2]}"


def test_the_folder_is_found_past_bookkeeping_and_huge_first_lines(
    fake_claude: FakeClaude, work: Path
) -> None:
    big: dict[str, object] = {**started(work / "alpha"), "message": {"content": "x" * 200_000}}
    bookkeeping: list[dict[str, object]] = [{"type": "mode"}] * 50
    conversation(fake_claude, 1, work / "alpha", [*bookkeeping, big])
    [found] = history.recent(fake_claude.root / "projects", 10)
    assert found.cwd == str(work / "alpha")
    assert found.title == "alpha"  # nothing better to call it


def test_desktop_app_and_misfiled_conversations_are_left_out(
    fake_claude: FakeClaude, work: Path
) -> None:
    conversation(fake_claude, 1, work / "alpha", [started(work / "alpha", "claude-desktop")])
    path = conversation(fake_claude, 2, work / "alpha", [started(work / "beta")])  # moved
    write_jsonl(path.parent / "subagents" / f"{IDS[3]}.jsonl", [started(work / "alpha")])
    assert history.recent(fake_claude.root / "projects", 10) == []
    desktop = history.recent(fake_claude.root / "projects", 10, include_desktop=True)
    assert [c.session_id for c in desktop] == [IDS[1]]


def test_claude_starts_and_resumes_by_id_only(fake_claude: FakeClaude, work: Path) -> None:
    conversation(fake_claude, 1, work / "alpha", [started(work / "alpha")])
    agent = ClaudeCode(AgentOptions(), root=fake_claude.root)
    [past] = agent.recent(5)
    assert agent.start_command(str(work)) == ["claude"]
    assert agent.resume_command(past) == ["claude", "--resume", IDS[1]]
    odd = type(past)(past.agent, "--dangerous", past.title, past.cwd, past.last_active)
    assert agent.resume_command(odd) is None


def test_the_launcher_offers_folders_and_conversations_not_already_running(
    fake_claude: FakeClaude, work: Path
) -> None:
    for n, name in ((1, "alpha"), (2, "beta"), (3, "alpha")):
        conversation(fake_claude, n, work / name, [
            started(work / name), {"type": "custom-title", "customTitle": f"talk {n}"},
        ])  # fmt: skip
    agent = ClaudeCode(AgentOptions(), root=fake_claude.root)
    launcher = Launcher([agent], home=str(work), here=str(work / "beta"))
    new = launcher.new()
    assert [c.cwd for c in new] == [str(work / "beta"), str(work / "alpha")]
    assert new[0].label == "~/beta"
    assert new[0].detail == "where caseback started"
    assert new[1].detail.startswith("used ")
    assert new[0].command == ("claude",)
    assert new[0].env == ("CLAUDE_CONFIG_DIR",)
    resume = launcher.resume(running={f"claude:{IDS[3]}"})
    assert [c.label for c in resume] == ["talk 2", "talk 1"]
    assert resume[0].command == ("claude", "--resume", IDS[2])


def test_the_picker_narrows_by_every_word_typed(fake_claude: FakeClaude, work: Path) -> None:
    for n, name in ((1, "alpha"), (2, "beta")):
        conversation(fake_claude, n, work / name, [started(work / name)])
    launcher = Launcher([ClaudeCode(root=fake_claude.root)], home=str(work), here="/nowhere")
    picker = Picker("x", launcher.new())
    picker.typed = "~/ ALP"
    assert [c.label for c in picker.shown] == ["~/alpha"]


def test_a_started_command_is_quoted_and_keeps_its_pane_open_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/opt/my tools/{name}")
    line = tmux_module.shell_line(["claude", "--resume", "a b"])
    assert line is not None
    assert line.startswith("'/opt/my tools/claude' --resume 'a b' || {")
    assert "read _" in line
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert tmux_module.shell_line(["claude"]) is None


def test_recent_folders_are_just_the_ones_you_used(fake_claude: FakeClaude, work: Path) -> None:
    for name in ("api", "web"):
        (work / "alpha" / name).mkdir()
    conversation(fake_claude, 1, work / "alpha", [started(work / "alpha")])
    launcher = Launcher([ClaudeCode(root=fake_claude.root)], home=str(work), here="/nowhere")
    assert [c.label for c in launcher.new()] == ["~/alpha"]  # not every folder inside it


def test_browsing_lists_one_folder_by_name(fake_claude: FakeClaude, work: Path) -> None:
    (work / "alpha" / "api").mkdir()
    (work / "alpha" / ".git").mkdir()
    conversation(fake_claude, 1, work / "alpha", [started(work / "alpha")])
    launcher = Launcher([ClaudeCode(root=fake_claude.root)], home=str(work), here=str(work))
    launcher.new()  # notes which folders you've used
    shown = launcher.browse("~/")
    assert [c.label for c in shown] == ["./", "alpha/", "beta/"]
    assert [c.cwd for c in shown] == [str(work), str(work / "alpha"), str(work / "beta")]
    assert shown[0].detail == "start here"
    assert shown[1].detail.startswith("used ")
    assert [c.label for c in launcher.browse("~/AL")] == ["alpha/"]
    assert [c.label for c in launcher.browse(f"{work}/alpha/")] == ["./", "api/"]  # no hidden
    assert launcher.browse("~/nothing/here/") == []


def test_going_up_a_folder(work: Path) -> None:
    launcher = Launcher([ClaudeCode(root=work / "none")], home=str(work), here=str(work))
    assert launcher.folder_path(str(work / "alpha")) == "~/alpha/"
    assert launcher.up("~/alpha/") == "~/"
    assert launcher.up("~/alpha/ap") == "~/"  # what was typed after it goes too
    assert launcher.up("/") == "/"


class Starter(ClaudeCode):
    """A second agent for the launcher: starts `other`, with one past conversation."""

    id, name = "other", "Other Agent"
    chooses_model = names_sessions = False

    def __init__(self, last_active: float, cwd: str) -> None:
        super().__init__()
        self.last_active, self.cwd = last_active, cwd

    def recent(self, limit: int) -> list[Conversation]:
        return [Conversation(self.id, IDS[4], "Port the parser", self.cwd, self.last_active)]

    def start_command(self, cwd: str) -> list[str] | None:
        return ["other"]

    def resume_command(self, conversation: Conversation) -> list[str] | None:
        return ["other", "--resume", conversation.session_id]


def test_with_two_agents_each_folder_is_listed_once_then_you_pick_the_agent(
    fake_claude: FakeClaude, work: Path
) -> None:
    conversation(fake_claude, 1, work / "alpha", [started(work / "alpha")])
    claude = ClaudeCode(root=fake_claude.root)
    other = Starter(time.time(), str(work / "beta"))  # used more recently than Claude
    launcher = Launcher([claude, other], home=str(work), here=str(work / "alpha"))
    new = launcher.new()
    assert [c.label for c in new] == ["~/alpha", "~/beta"]  # no repeats per agent
    agents = launcher.agents_in(new[0])
    assert [(c.label, c.command, c.cwd) for c in agents] == [
        ("Other Agent", ("other",), str(work / "alpha")),  # the one you used last first
        ("Claude Code", ("claude",), str(work / "alpha")),
    ]


def test_past_conversations_from_two_agents_say_whose(fake_claude: FakeClaude, work: Path) -> None:
    conversation(fake_claude, 1, work / "alpha", [
        started(work / "alpha"), {"type": "ai-title", "aiTitle": "Fix the build"},
    ])  # fmt: skip
    other = Starter(time.time(), str(work / "beta"))
    launcher = Launcher([ClaudeCode(root=fake_claude.root), other], str(work), str(work))
    found = launcher.resume(running=set())
    assert [c.label for c in found] == ["Port the parser", "Fix the build"]
    assert found[0].detail.endswith("·  Other Agent")
    assert found[1].detail.endswith("·  Claude Code")
    assert found[0].command == ("other", "--resume", IDS[4])


@pytest.mark.parametrize(
    ("script", "stays"),
    [
        ("exit 3", True),
        ("exit 130", True),
        ("kill -KILL $$", True),  # failed or crashed
        ("kill -SEGV $$", True),
        ("exit 0", False),
        ("kill -TERM $$", False),
        ("kill -HUP $$", False),  # asked to stop: X, or SIGHUP
    ],
)
def test_a_pane_stays_open_only_when_its_agent_failed(script: str, stays: bool) -> None:
    # a session closed with X is stopped by a signal: its pane goes with it
    line = tmux_module.shell_line(["sh", "-c", script])
    assert line is not None
    done = subprocess.run(
        ["sh", "-c", line], input="\n", capture_output=True, text=True, timeout=10, check=False
    )
    assert ("ended with an error" in done.stdout) is stays


# ── the model and name of a new session ─────────────────────────────────────
def asked_for(launcher: Launcher, folder: Path) -> list[str]:
    """Walks `n` in `folder` choosing the first offer each time; the titles asked."""
    [choice] = [c for c in launcher.new() if c.cwd == str(folder)]
    titles = []
    while (question := launcher.question(choice)) is not None:
        titles.append(question.title)
        choice = question.options()[0]
    return titles


def test_a_new_claude_session_is_asked_its_model_then_its_name(work: Path) -> None:
    claude = ClaudeCode(root=work / "none")
    launcher = Launcher([claude], home=str(work), here=str(work / "alpha"))
    [folder] = [c for c in launcher.new() if c.cwd == str(work / "alpha")]
    on = launcher.question(folder)
    assert on is not None
    assert on.title == "Claude Code in ~/alpha, on"
    offered = on.options()
    assert [(c.label, c.model) for c in offered][:3] == [
        ("default", ""),
        ("fable", "fable"),
        ("opus", "opus"),
    ]
    typed = on.typed("claude-opus-5-5[1m]")  # a model not listed
    assert (typed.model, typed.detail) == ("claude-opus-5-5[1m]", "as typed")
    named = launcher.question(typed)
    assert named is not None
    assert named.title == "Claude Code in ~/alpha, named"
    assert [c.label for c in named.options()] == ["no name"]
    choice = named.typed("  fix\tthe   parser ")
    assert choice.name == "fix the parser"
    assert launcher.question(choice) is None  # nothing more to ask
    ready = launcher.ready(choice)
    assert ready is not None
    assert ready.command == ("claude", "--model=claude-opus-5-5[1m]", "--name=fix the parser")
    # the defaults change nothing
    default_then_nameless = launcher.question(on.options()[0])
    assert default_then_nameless is not None
    plain = launcher.ready(default_then_nameless.options()[0])
    assert plain is not None
    assert plain.command == ("claude",)


def test_agents_that_cant_name_a_session_arent_asked_to(work: Path) -> None:
    class Picky(Starter):
        chooses_model = True

        def models(self) -> list[ModelOption]:
            return [ModelOption("m1", "Model One", "fast")]

        def start_with(
            self,
            cwd: str,
            *,
            model: str = "",
            name: str = "",
            prompt: str = "",
            read_only: bool = False,
        ) -> list[str] | None:
            assert not name
            return ["other", f"--model={model}"] if model else ["other"]

    launcher = Launcher([Picky(time.time(), str(work))], home=str(work), here=str(work / "beta"))
    assert asked_for(launcher, work / "beta") == ["Other Agent in ~/beta, on"]
    [folder] = [c for c in launcher.new() if c.cwd == str(work / "beta")]
    question = launcher.question(folder)
    assert question is not None
    one = question.options()[1]
    assert (one.label, one.detail) == ("Model One", "fast")
    assert launcher.question(one) is None
    ready = launcher.ready(one)
    assert ready is not None
    assert ready.command == ("other", "--model=m1")


def test_resuming_asks_nothing(fake_claude: FakeClaude, work: Path) -> None:
    conversation(fake_claude, 1, work / "alpha", [started(work / "alpha")])
    launcher = Launcher([ClaudeCode(root=fake_claude.root)], home=str(work), here=str(work))
    [past] = launcher.resume(running=set())
    assert launcher.question(past) is None
    assert launcher.ready(past) == past


def test_a_model_id_from_an_agents_files_goes_into_a_command_only_if_it_looks_like_one(
    work: Path,
) -> None:
    class Listed(Starter):
        chooses_model = True

        def models(self) -> list[ModelOption]:
            return [ModelOption(m) for m in (
                "gpt-6.2-sol", "claude-opus-5-5[1m]", "--dangerously-skip", "a b", "x;rm", ""
            )]  # fmt: skip

    launcher = Launcher([Listed(time.time(), str(work))], home=str(work), here=str(work / "beta"))
    [folder] = [c for c in launcher.new() if c.cwd == str(work / "beta")]
    question = launcher.question(folder)
    assert question is not None
    assert [c.model for c in question.options()] == ["", "gpt-6.2-sol", "claude-opus-5-5[1m]"]
