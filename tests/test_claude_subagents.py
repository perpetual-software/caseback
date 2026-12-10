from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from caseback.agents.claude.subagents import SubAgents
from caseback.model import Activity, SubAgent
from caseback.ui.text import Painter
from caseback.ui.view import Context, _subagent_rows

from conftest import NOW, iso


def meta(folder: Path, agent: str, call: str, **extra: Any) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    data = {"agentType": "Explore", "description": "Find the lock files", "toolUseId": call,
            "model": "claude-haiku-5-5", "finished": False, **extra}  # fmt: skip
    (folder / f"agent-{agent}.meta.json").write_text(json.dumps(data))


def said(
    folder: Path, agent: str, *tools: str, context: int = 30_000, at: float = NOW,
    message_id: str = "",
) -> None:  # fmt: skip
    record = {
        "type": "assistant", "timestamp": iso(at), "isSidechain": True,
        "message": {
            "id": message_id,
            "model": "claude-haiku-5-5",
            "usage": {"input_tokens": 10, "cache_read_input_tokens": context - 10,
                      "output_tokens": 200},
            "content": [{"type": "tool_use", "id": f"u{n}", "name": name,
                         "input": {"pattern": "*.lock"}} for n, name in enumerate(tools)],
        },
    }  # fmt: skip
    with (folder / f"agent-{agent}.jsonl").open("a") as fh:
        fh.write(json.dumps(record) + "\n")


def test_a_running_sub_agent_is_read_from_its_own_transcript(tmp_path: Path) -> None:
    folder = tmp_path / "sid" / "subagents"
    meta(folder, "a1", "toolu_1")
    said(folder, "a1", "Glob", "Grep", at=NOW - 120)
    agents = SubAgents(folder)
    [sub] = agents.running({"toolu_1": "find locks"}, frozenset({"toolu_1"}))
    assert (sub.agent_id, sub.kind, sub.description, sub.model) == (
        "a1",
        "Explore",
        "Find the lock files",
        "haiku-5-5",
    )
    assert (sub.context_tokens, sub.output_tokens, sub.tool_calls) == (30_000, 200, 2)
    assert sub.background
    assert sub.started_at == NOW - 120
    assert sub.last_action.startswith("Grep")
    said(folder, "a1", "Read", context=45_000)  # it carries on: only what's new is read
    [sub] = agents.running({"toolu_1": ""}, frozenset())
    assert (sub.context_tokens, sub.tool_calls, sub.background) == (45_000, 3, False)


def test_a_finished_sub_agent_is_not_shown_and_is_said_to_have_finished(tmp_path: Path) -> None:
    folder = tmp_path / "subagents"
    meta(folder, "a1", "toolu_1")
    said(folder, "a1", "Read", at=NOW - 60)
    meta(folder, "a2", "toolu_2")
    agents = SubAgents(folder)
    assert len(agents.running({"toolu_1": "", "toolu_2": ""}, frozenset())) == 2
    assert len(agents._readers) == 2
    meta(folder, "a1", "toolu_1", finished=True)
    shown = agents.running({"toolu_1": "", "toolu_2": ""}, frozenset())
    assert [a.agent_id for a in shown] == ["a2"]
    assert agents.finished == {"toolu_1"}
    assert list(agents._readers) == [folder / "agent-a2.jsonl"]


def test_a_rewritten_sub_agent_transcript_resets_cleanly(tmp_path: Path) -> None:
    folder = tmp_path / "sid" / "subagents"
    meta(folder, "a1", "toolu_1")
    said(folder, "a1", "Glob", "Grep", context=30_000, at=NOW - 120)
    agents = SubAgents(folder)
    [sub] = agents.running({"toolu_1": ""}, frozenset())
    assert (sub.tool_calls, sub.output_tokens) == (2, 200)
    (folder / "agent-a1.jsonl").unlink()
    said(folder, "a1", "Read", context=12_000, at=NOW - 30)
    [sub] = agents.running({"toolu_1": ""}, frozenset())
    assert (sub.context_tokens, sub.tool_calls, sub.output_tokens) == (12_000, 1, 200)
    # no new lines on the next look: the reset stats stay, not an empty SubAgent
    [again] = agents.running({"toolu_1": ""}, frozenset())
    assert (again.context_tokens, again.tool_calls, again.output_tokens) == (12_000, 1, 200)


def test_a_sub_agent_not_written_yet_shows_what_was_asked(tmp_path: Path) -> None:
    [sub] = SubAgents(tmp_path / "none").running({"toolu_9": "Explore: find locks"}, frozenset())
    assert sub == SubAgent(description="Explore: find locks")


def test_odd_meta_files_are_skipped(tmp_path: Path) -> None:
    folder = tmp_path / "subagents"
    folder.mkdir()
    (folder / "agent-x.meta.json").write_text("not json")
    (folder / "agent-y.meta.json").write_text("[1]")
    (folder / "agent-z.meta.json").write_text(json.dumps({"toolUseId": 7}))
    [sub] = SubAgents(folder).running({"toolu_1": "asked"}, frozenset())
    assert sub.description == "asked"


def test_cards_show_up_to_three_sub_agents_then_how_many_more() -> None:
    subs = [
        SubAgent(kind="Explore", description=f"job {n}", model="haiku-5-5",
                 context_tokens=38_000, tool_calls=n, started_at=NOW - 60)
        for n in range(5)
    ]  # fmt: skip
    ctx = Context(now=NOW, width=100, home="/home/dev", painter=Painter(color=False))
    rows = _subagent_rows(Activity(subagents=subs), ctx)
    text = ["".join(seg for seg, _ in row) for row in rows]
    assert text[0] == "⑂ Explore  haiku-5-5  ctx 38k  1m00s  job 0"
    assert text[1] == "⑂ Explore  haiku-5-5  ctx 38k  ⚙ 1  1m00s  job 1"
    assert text[3:] == ["⑂ +2 more"]


def test_a_message_written_a_block_at_a_time_counts_its_output_once(tmp_path: Path) -> None:
    # Claude Code writes one record per content block, each repeating the message's usage
    folder = tmp_path / "sid" / "subagents"
    meta(folder, "a1", "toolu_1")
    said(folder, "a1", "Glob", message_id="msg_1")
    said(folder, "a1", "Grep", message_id="msg_1")
    said(folder, "a1", "Read", message_id="msg_2")
    [sub] = SubAgents(folder).running({"toolu_1": "find locks"}, frozenset({"toolu_1"}))
    assert (sub.output_tokens, sub.tool_calls) == (400, 3)
