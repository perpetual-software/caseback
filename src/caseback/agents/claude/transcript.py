"""Incremental reader for Claude Code transcripts (`~/.claude/projects/<dir>/<session>.jsonl`).

The first read parses the whole file. Every later read parses only the bytes
appended since, so full-history totals stay cheap on multi-megabyte transcripts.

The format is Claude Code's internal one and is not documented. The parser
reads only the fields it needs, skips anything it does not recognise, and
never raises on odd input.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any

from caseback.model import Activity, Event, EventKind, Tokens

AGENT_TOOLS = frozenset({"Task", "Agent"})
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
SPARK_HISTORY_MINUTES = 120
_SEEN_MESSAGES = 256  # message ids remembered for de-duplicating usage
_RECAP_SUFFIX = re.compile(r"\s*\(disable recaps in /config\)\s*$")
_SUMMARY_KEYS = ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt")

Record = dict[str, Any]


def parse_timestamp(value: object) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def short_tool(name: str) -> str:
    """`mcp__claude_ai_Gmail__search` -> `Gmail`; built-in tools are unchanged."""
    if name.startswith("mcp__"):
        parts = name.split("__")
        server = parts[1] if len(parts) > 1 and parts[1] else "mcp"
        return server.removeprefix("claude_ai_")
    return name


def short_model(model_id: str) -> str:
    """`claude-opus-5-5` -> `opus-5-5`."""
    return model_id.removeprefix("claude-")


def summarize_tool(name: str, tool_input: object) -> str:
    """One line for a tool call: its name plus the most telling argument."""
    label = short_tool(name)
    if isinstance(tool_input, dict):
        for key in _SUMMARY_KEYS:
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                return f"{label}: {value}"
    return label


def _text_of(content: object) -> str:
    """Plain text from a message `content` (a string, or a list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


class Transcript:
    """Parser state for one transcript file plus the `Activity` it has built."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._reset()

    def _reset(self) -> None:
        self.offset = 0
        self.title = ""
        self.custom_title = ""
        self.activity = Activity()
        # tool_use id -> (tool name, one-line summary), for calls with no result yet
        self._pending: dict[str, tuple[str, str]] = {}
        # message id -> usage already counted (Claude Code repeats it on every content block)
        self._counted: OrderedDict[str, Tokens] = OrderedDict()

    @property
    def display_title(self) -> str:
        return self.custom_title or self.title

    # ── reading ─────────────────────────────────────────────────────────────
    def update(self, now: float) -> None:
        """Parse whatever has been appended since the last call."""
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size < self.offset:  # rewritten or truncated: start again
            self._reset()
        if size == self.offset:
            return
        try:
            with self.path.open("rb") as fh:
                fh.seek(self.offset)
                data = fh.read(size - self.offset)
        except OSError:
            return
        end = data.rfind(b"\n")
        if end < 0:
            return  # only part of a line so far; wait for the rest
        self.offset += end + 1
        for raw in data[: end + 1].splitlines():
            try:
                record = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(record, dict):
                self._ingest(record)
        self._derive(now)

    def _derive(self, now: float) -> None:
        a = self.activity
        a.agents_running = sum(1 for name, _ in self._pending.values() if name in AGENT_TOOLS)
        a.waiting_on = next(
            (s for name, s in reversed(self._pending.values()) if name not in AGENT_TOOLS), ""
        )
        cutoff = int(now // 60) - SPARK_HISTORY_MINUTES
        for minute in [m for m in a.tool_calls_per_minute if m < cutoff]:
            del a.tool_calls_per_minute[minute]

    # ── records ─────────────────────────────────────────────────────────────
    def _ingest(self, d: Record) -> None:
        kind = d.get("type")
        ts = parse_timestamp(d["timestamp"]) if d.get("timestamp") else 0.0
        a = self.activity
        if kind == "ai-title":
            self.title = str(d.get("aiTitle") or "")
        elif kind == "custom-title":
            self.custom_title = str(d.get("customTitle") or "")
        elif kind == "last-prompt":
            a.last_prompt = str(d.get("lastPrompt") or a.last_prompt)
        elif kind == "permission-mode":
            a.permission_mode = str(d.get("permissionMode") or a.permission_mode)
        elif kind == "system":
            self._system(d, ts)
        elif kind in ("assistant", "user"):
            if not d.get("isSidechain"):
                if isinstance(d.get("gitBranch"), str) and d["gitBranch"]:
                    a.git_branch = d["gitBranch"]
                if isinstance(d.get("permissionMode"), str) and d["permissionMode"]:
                    a.permission_mode = d["permissionMode"]
            message = d.get("message")
            if isinstance(message, dict):
                if kind == "assistant":
                    self._assistant(d, message, ts)
                else:
                    self._user(d, message, ts)

    def _system(self, d: Record, ts: float) -> None:
        a = self.activity
        subtype = d.get("subtype")
        if subtype == "turn_duration" and isinstance(d.get("durationMs"), int | float):
            a.turn_durations_ms.append(int(d["durationMs"]))
            a.last_turn_end = ts
        elif subtype == "away_summary" and d.get("content"):
            a.recap = _RECAP_SUFFIX.sub("", str(d["content"]))
            a.recap_at = ts

    def _count_usage(self, message: Record) -> None:
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return
        new = Tokens(
            input=int(usage.get("input_tokens") or 0),
            output=int(usage.get("output_tokens") or 0),
            cache_read=int(usage.get("cache_read_input_tokens") or 0),
            cache_write=int(usage.get("cache_creation_input_tokens") or 0),
        )
        msg_id = str(message.get("id") or "")
        old = self._counted.pop(msg_id, Tokens()) if msg_id else Tokens()
        total = self.activity.tokens
        total.input += new.input - old.input
        total.output += new.output - old.output
        total.cache_read += new.cache_read - old.cache_read
        total.cache_write += new.cache_write - old.cache_write
        if msg_id:
            self._counted[msg_id] = new
            while len(self._counted) > _SEEN_MESSAGES:
                self._counted.popitem(last=False)

    def _assistant(self, d: Record, message: Record, ts: float) -> None:
        a = self.activity
        side = bool(d.get("isSidechain"))
        self._count_usage(message)
        if not side:
            if message.get("model"):
                a.model_id = str(message["model"])
                a.model = short_model(a.model_id)
            usage = message.get("usage")
            if isinstance(usage, dict):
                context = sum(
                    int(usage.get(k) or 0)
                    for k in (
                        "input_tokens",
                        "cache_read_input_tokens",
                        "cache_creation_input_tokens",
                    )
                )
                if context:
                    a.context_tokens = context
                    a.peak_context_tokens = max(a.peak_context_tokens, context)
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                name = str(block.get("name") or "tool")
                tool_input = block.get("input")
                summary = summarize_tool(name, tool_input)
                self._pending[str(block.get("id") or "")] = (name, summary)
                if name in EDIT_TOOLS and isinstance(tool_input, dict):
                    path = tool_input.get("file_path") or tool_input.get("notebook_path")
                    if isinstance(path, str) and path:
                        a.files.pop(path, None)
                        a.files[path] = ts
                if not side:
                    a.tools[short_tool(name)] += 1
                    a.last_action = summary
                    self._event(ts, "tool", summary)
                    if ts:
                        a.tool_calls_per_minute[int(ts // 60)] += 1
            elif block.get("type") == "text" and not side:
                text = str(block.get("text") or "")
                if text.strip():
                    a.last_action = "said: " + text
                    self._event(ts, "said", text)

    def _user(self, d: Record, message: Record, ts: float) -> None:
        a = self.activity
        side = bool(d.get("isSidechain"))
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tool = self._pending.pop(str(block.get("tool_use_id") or ""), None)
            if block.get("is_error"):
                a.errors += 1
                if not side:
                    label = short_tool(tool[0]) if tool else "tool"
                    self._event(ts, "error", f"{label}: {_text_of(block.get('content'))}")
        if side or d.get("isMeta"):
            return
        text = _text_of(content)
        # tool results and text the harness injects (<command-name>, …) are not prompts
        if text.strip() and not text.lstrip().startswith("<"):
            a.last_prompt = text  # a later `last-prompt` record, if any, has the final word
            a.last_prompt_at = ts
            self._event(ts, "prompt", text)

    def _event(self, ts: float, kind: EventKind, text: str) -> None:
        self.activity.recent.append(Event(ts, kind, text))
