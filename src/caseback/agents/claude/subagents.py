"""The sub-agents a Claude Code session has running, each as a row of its own.

Claude Code writes each sub-agent's transcript beside the session's, in
`<session id>/subagents/agent-<id>.jsonl`, with `agent-<id>.meta.json` saying what kind
of agent it is, what it was asked, its model, the tool call that started it
(`toolUseId`) and, once it has, that it `finished`. Which sub-agents are running comes
from the session's own transcript (the agent calls still open, or launched into the
background and not yet reported back), so one left behind by a crashed session isn't
shown for ever; the meta file and the sub-agent's transcript say the rest.
"""

from __future__ import annotations

import json
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path

from caseback.agents.claude.transcript import short_model, summarize_tool
from caseback.agents.io import JsonlTail, parse_timestamp
from caseback.model import SubAgent

META = ".meta.json"
SEEN_MESSAGES = 256  # messages whose output is remembered, to count each once


class _Reader:
    """One sub-agent's transcript, read as it grows."""

    def __init__(self, path: Path) -> None:
        self.agent = SubAgent()
        self._counted: OrderedDict[str, int] = OrderedDict()  # message id -> output counted
        self._tail = JsonlTail(path, on_reset=self._reset)

    def _reset(self) -> None:
        self.agent = replace(SubAgent(), agent_id=self.agent.agent_id)
        self._counted.clear()

    def update(self) -> SubAgent:
        lines = self._tail.read_lines()
        a = self.agent
        for raw in lines:
            try:
                d = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(d, dict):
                continue
            ts = parse_timestamp(d.get("timestamp")) if d.get("timestamp") else 0.0
            if ts:
                a.started_at = a.started_at or ts
                a.last_active = max(a.last_active, ts)
            message = d.get("message")
            if d.get("type") != "assistant" or not isinstance(message, dict):
                continue
            if isinstance(message.get("model"), str) and message["model"]:
                a.model = short_model(message["model"])
            usage = message.get("usage")
            if isinstance(usage, dict):
                parts = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                a.context_tokens = sum(_int(usage.get(k)) for k in parts) or a.context_tokens
                # one record per content block, each repeating the message's usage: a
                # message counts once, as its latest record says
                msg_id = str(message.get("id") or "")
                output = _int(usage.get("output_tokens"))
                a.output_tokens += output - (self._counted.pop(msg_id, 0) if msg_id else 0)
                if msg_id:
                    self._counted[msg_id] = output
                    while len(self._counted) > SEEN_MESSAGES:
                        self._counted.popitem(last=False)
            content = message.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    a.tool_calls += 1
                    a.last_action = summarize_tool(str(block.get("name") or ""), block.get("input"))
        return a


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


class SubAgents:
    """The running sub-agents of one session, from its `subagents` folder."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._metas: dict[Path, tuple[float, dict[str, object]]] = {}  # path -> (mtime, meta)
        self._readers: dict[Path, _Reader] = {}
        self.finished: frozenset[str] = frozenset()  # of the calls asked about, the finished

    def running(self, calls: dict[str, str], background: frozenset[str]) -> list[SubAgent]:
        """The sub-agents of these running agent calls (tool id -> what was asked)."""
        self.finished = frozenset()
        if not calls:
            self._readers.clear()
            return []
        by_call = self._by_call()
        out: list[SubAgent] = []
        finished: set[str] = set()
        for tool_id, asked in calls.items():
            found = by_call.get(tool_id)
            if found is None:  # not written yet: what the session asked for
                out.append(SubAgent(description=asked, background=tool_id in background))
                continue
            path, meta = found
            if meta.get("finished") is True:
                finished.add(tool_id)
                continue
            reader = self._readers.get(path)
            if reader is None:
                reader = self._readers[path] = _Reader(path)
            agent = reader.update()
            agent.agent_id = path.stem.removeprefix("agent-")
            agent.kind = _str(meta.get("agentType"))
            agent.description = _str(meta.get("description")) or asked
            agent.model = agent.model or short_model(_str(meta.get("model")))
            agent.background = tool_id in background
            out.append(replace(agent))
        self.finished = frozenset(finished)
        wanted = {by_call[c][0] for c in calls if c in by_call and c not in finished}
        self._readers = {p: r for p, r in self._readers.items() if p in wanted}
        return sorted(out, key=lambda a: a.started_at or float("inf"))

    def _by_call(self) -> dict[str, tuple[Path, dict[str, object]]]:
        """Each meta file's tool call -> (the sub-agent's transcript, its meta)."""
        out: dict[str, tuple[Path, dict[str, object]]] = {}
        try:
            metas = [p for p in self.folder.iterdir() if p.name.endswith(META)]
        except OSError:
            return out
        kept: dict[Path, tuple[float, dict[str, object]]] = {}
        for path in metas:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            cached = self._metas.get(path)
            if cached is None or cached[0] != mtime:
                try:
                    meta = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
                cached = (mtime, meta if isinstance(meta, dict) else {})
            kept[path] = cached
            call = cached[1].get("toolUseId")
            if isinstance(call, str) and call:
                out[call] = (path.with_name(path.name.removesuffix(META) + ".jsonl"), cached[1])
        self._metas = kept
        return out


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""
