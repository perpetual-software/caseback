"""Shared helpers: build Claude Code session files and transcripts by hand.

Fixtures are written from scratch, never copied from real transcripts, which
carry account ids and private prompts.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from caseback.agents import process
from caseback.agents.claude.sessions import encode_cwd
from caseback.ui import tmux as tmux_module

NOW = 1_800_000_000.0  # 2027-01-15 08:00:00 UTC
Record = dict[str, Any]


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat().replace("+00:00", "Z")


def prompt(text: str, at: float = NOW - 60, **extra: Any) -> Record:
    return {
        "type": "user",
        "timestamp": iso(at),
        "message": {"role": "user", "content": text},
        **extra,
    }


def tool_use(
    tool_id: str,
    name: str,
    tool_input: dict[str, Any],
    at: float = NOW - 50,
    *,
    msg_id: str | None = None,
    usage: dict[str, int] | None = None,
    model: str = "claude-opus-5-5",
    **extra: Any,
) -> Record:
    return {
        "type": "assistant",
        "timestamp": iso(at),
        "message": {
            "id": msg_id or f"msg_{tool_id}",
            "model": model,
            "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}],
            "usage": usage or {"input_tokens": 10, "output_tokens": 100},
        },
        **extra,
    }


def tool_result(
    tool_id: str, *, error: bool = False, content: str = "ok", at: float = NOW - 45
) -> Record:
    return {
        "type": "user",
        "timestamp": iso(at),
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "is_error": error,
                    "content": content,
                }
            ],
        },
    }


def said(text: str, at: float = NOW - 40, msg_id: str = "msg_said") -> Record:
    return {
        "type": "assistant",
        "timestamp": iso(at),
        "message": {
            "id": msg_id,
            "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 5, "output_tokens": 20},
        },
    }


def write_jsonl(path: Path, records: list[Record], *, append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if append else "w") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")


class FakeClaude:
    """A throwaway `~/.claude` with session files and transcripts."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "sessions").mkdir(parents=True)
        (root / "projects").mkdir()
        self.alive: set[int] = set()

    def session(
        self,
        pid: int,
        session_id: str,
        cwd: str,
        *,
        status: str | None = "idle",
        alive: bool = True,
        entrypoint: str = "cli",
        **extra: Any,
    ) -> None:
        data: Record = {
            "pid": pid,
            "sessionId": session_id,
            "cwd": cwd,
            "startedAt": int((NOW - 3600) * 1000),
            "entrypoint": entrypoint,
            "version": "2.1.0",
            **extra,
        }
        if status is not None:
            data["status"] = status
            data["statusUpdatedAt"] = int((NOW - 30) * 1000)
        (self.root / "sessions" / f"{pid}.json").write_text(json.dumps(data))
        if alive:
            self.alive.add(pid)

    def transcript(self, cwd: str, session_id: str, records: list[Record]) -> Path:
        path = self.root / "projects" / encode_cwd(cwd) / f"{session_id}.jsonl"
        write_jsonl(path, records)
        return path

    def is_alive(self, pid: int) -> bool:
        return pid in self.alive


@pytest.fixture(autouse=True)
def no_real_tmux(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point any tmux call at an empty socket directory, never at a real server.

    Tests run from inside tmux would otherwise reach the developer's own sessions.
    """
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path_factory.mktemp("tmux")))


@pytest.fixture(autouse=True)
def no_real_agents_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never look at the agents installed on the developer's machine, whose versions
    would otherwise mark the test sessions as having an update."""
    monkeypatch.setattr(process, "program_path", lambda program: None)
    monkeypatch.setattr(process, "replaced_since", lambda program, started_at, slack=60: False)


@pytest.fixture(autouse=True)
def no_real_process_start_times(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake sessions' pids may be real processes here: never ask when those started."""
    monkeypatch.setattr("caseback.agents.claude.sessions.start_time", lambda pid: None)


@pytest.fixture(autouse=True)
def no_real_cache_or_config(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep personal model preferences, routing rules and saved limits out of tests."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("config")))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("cache")))


@pytest.fixture(autouse=True)
def no_real_antigravity(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never read the developer's own Antigravity CLI sessions (`~/.gemini`)."""
    empty = tmp_path_factory.mktemp("antigravity")
    monkeypatch.setattr("caseback.agents.antigravity.agent.default_root", lambda: empty)
    # nor its processes, nor run the real `agy`
    monkeypatch.setattr("caseback.agents.antigravity.processes.run_command", lambda args: "")
    monkeypatch.setattr("caseback.agents.antigravity.usage.run_usage", lambda: "")


@pytest.fixture(autouse=True)
def no_real_codex(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never read the developer's own Codex CLI sessions (`~/.codex`), nor its processes."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path_factory.mktemp("codex") / "missing"))
    monkeypatch.setattr("caseback.agents.locked.run_command", lambda args: "")


@pytest.fixture
def fake_claude(tmp_path: Path) -> FakeClaude:
    return FakeClaude(tmp_path / "claude")


@pytest.fixture
def isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    return cache


SnapshotCheck = Callable[[str, str], None]


@pytest.fixture
def snapshot(request: pytest.FixtureRequest) -> SnapshotCheck:
    """Compare text to tests/snapshots/<name>; UPDATE_SNAPSHOTS=1 rewrites it."""
    import os

    def check(name: str, actual: str) -> None:
        path = Path(request.path).parent / "snapshots" / name
        if os.environ.get("UPDATE_SNAPSHOTS") == "1" or not path.exists():
            path.write_text(actual)
            if os.environ.get("UPDATE_SNAPSHOTS") != "1":
                pytest.fail(f"snapshot {name} was missing and has been written; re-run")
        assert actual == path.read_text(), f"{name} changed; re-run with UPDATE_SNAPSHOTS=1"

    return check


# ── a real tmux server of the tests' own ────────────────────────────────────
Run = Callable[[list[str]], str | None]


@pytest.fixture
def real_tmux(monkeypatch: pytest.MonkeyPatch) -> Iterator[Run]:
    if shutil.which("tmux") is None:
        pytest.skip("tmux isn't installed")
    # its own server, never yours; a short path, as sockets' paths are limited (104 on macOS)
    sockets = tempfile.mkdtemp(prefix="cb-", dir="/tmp")
    monkeypatch.setenv("TMUX_TMPDIR", sockets)

    def run(args: list[str]) -> str | None:
        return tmux_module.run_tmux(["-L", "restart-test", "-f", "/dev/null", *args])

    yield run
    run(["kill-server"])
    shutil.rmtree(sockets, ignore_errors=True)


def wait_for(check: Callable[[], bool], seconds: float = 5) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def pane_format(run: Run, pane: str, fmt: str) -> str:
    return (run(["display-message", "-p", "-t", pane, fmt]) or "").strip()


def children(pid: str) -> list[int]:
    out = subprocess.run(["pgrep", "-P", pid], capture_output=True, text=True, check=False)
    return [int(p) for p in out.stdout.split()]
