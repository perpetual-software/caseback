"""Incremental reader for an Antigravity CLI transcript.

agy writes each conversation step as a line of JSON to
`brain/<conversation id>/.system_generated/logs/transcript_full.jsonl`: your
messages, the model's replies with their tool calls and token counts, and each
tool's result. A step is written once it's done, so a permission prompt still
open isn't there yet; `store.newest_step_status` says so instead.

The format is agy's own and undocumented (seen in Antigravity CLI 1.5.27).
Fields that aren't there are skipped, and odd lines are ignored.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from caseback.agents.io import (
    SPARK_HISTORY_MINUTES,
    JsonlTail,
    parse_timestamp,
    prune_sparkline,
)
from caseback.model import Activity, Event, EventKind

QUESTION_TOOL = "ask_question"
_PATH_KEYS = ("Path", "TargetFile", "AbsolutePath", "FilePath", "path", "file_path")
_SUMMARY_KEYS = ("CommandLine", *_PATH_KEYS, "Query", "Url", "SearchPath", "toolSummary")
_EDITS = re.compile(r"edit|write|replace|create_file")
_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_EXIT_CODE = re.compile(r"^Command exited with code (\d+)", re.M)

Record = dict[str, Any]


def summarize(name: str, args: object) -> str:
    """One line for a tool call: its name and the argument that says most."""
    if not isinstance(args, dict):
        return name
    if name == QUESTION_TOOL:
        questions = args.get("questions")
        if isinstance(questions, list) and questions and isinstance(questions[0], dict):
            return f"asked: {questions[0].get('question', '')}"
    for key in _SUMMARY_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value:
            return f"{name}: {value}"
    return name


class Transcript:
    """Parser state for one transcript, and the `Activity` it has built."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._tail = JsonlTail(path, on_reset=self._reset_state)
        self._reset_state()

    @property
    def offset(self) -> int:
        return self._tail.offset

    @offset.setter
    def offset(self, value: int) -> None:
        self._tail.offset = value

    def _reset_state(self) -> None:
        self.activity = Activity()
        self._pending: list[tuple[str, str]] = []  # (tool, summary) of calls with no result yet
        self._turn_start = 0.0
        self._turn_end = 0.0

    @property
    def waiting_tool(self) -> str:
        """The tool of the newest call that has no result yet, if any."""
        return self._pending[-1][0] if self._pending else ""

    @property
    def waiting_call(self) -> str:
        """That call in one line, such as `run_command: npm test`."""
        return self._pending[-1][1] if self._pending else ""

    def update(self, now: float) -> None:
        self._read()
        a = self.activity
        a.waiting_on = self._pending[-1][1] if self._pending else ""
        prune_sparkline(a.tool_calls_per_minute, now, SPARK_HISTORY_MINUTES)

    def _read(self) -> None:
        for raw in self._tail.read_lines():
            try:
                record = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(record, dict):
                self._ingest(record)

    def _ingest(self, d: Record) -> None:
        kind = d.get("type")
        ts = parse_timestamp(d.get("created_at")) if d.get("created_at") else 0.0
        if kind == "USER_INPUT":
            self._prompt(d, ts)
        elif kind == "PLANNER_RESPONSE":
            self._reply(d, ts)
        elif kind == "GENERIC" and self._pending and d.get("source") != "USER_EXPLICIT":
            if ts:
                self._turn_end = max(self._turn_end, ts)
            tool_name, summary = self._pending.pop(0)
            content = str(d.get("content") or "")
            match = _EXIT_CODE.search(content)
            if (match and match.group(1) != "0") or d.get("status") in ("ERROR", "FAILED"):
                self.activity.errors += 1
                detail = match.group(0) if match else summary
                self._event(ts, "error", f"{tool_name}: {detail}")

    def _finish_turn(self, end_ts: float) -> None:
        if self._turn_start > 0 and end_ts >= self._turn_start:
            self.activity.turn_durations_ms.append(int((end_ts - self._turn_start) * 1000))
            self._turn_start = 0.0
            self._turn_end = 0.0

    def _prompt(self, d: Record, ts: float) -> None:
        content = str(d.get("content") or "")
        match = _REQUEST.search(content)
        text = (match.group(1) if match else content).strip()
        if not text:
            return
        if self._turn_start > 0 and self._turn_end >= self._turn_start:
            self._finish_turn(self._turn_end)
        a = self.activity
        a.last_prompt, a.last_prompt_at = text, ts
        self._turn_start = ts
        self._turn_end = 0.0
        self._pending.clear()  # a new message means nothing earlier is still open
        self._event(ts, "prompt", text)

    def _reply(self, d: Record, ts: float) -> None:
        a = self.activity
        if ts:
            self._turn_end = max(self._turn_end, ts)
        model = d.get("model")
        if isinstance(model, str) and model:
            a.model = a.model_id = model
        fresh = _int(d.get("input_tokens"))
        cached = _int(d.get("cache_read_tokens"))
        a.tokens.input += fresh
        a.tokens.cache_read += cached
        a.tokens.output += _int(d.get("output_tokens"))
        if fresh or cached:
            a.context_tokens = fresh + cached
            a.peak_context_tokens = max(a.peak_context_tokens, a.context_tokens)
        a.context_window = _context_window(a.model_id, a.peak_context_tokens)
        said = str(d.get("content") or "").strip()
        if said:
            self._event(ts, "said", said)
            a.last_action = "said: " + " ".join(said.split())
            a.last_turn_end = ts
        calls = d.get("tool_calls")
        has_calls = False
        for call in calls if isinstance(calls, list) else []:
            if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                continue
            has_calls = True
            name, args = call["name"], call.get("args")
            summary = summarize(name, args)
            a.tools[name] += 1
            if ts:
                a.tool_calls_per_minute[int(ts // 60)] += 1
            a.last_action = summary
            self._pending.append((name, summary))
            self._event(ts, "tool", summary)
            if isinstance(args, dict) and _EDITS.search(name):
                path = next((args[k] for k in _PATH_KEYS if isinstance(args.get(k), str)), "")
                if path:
                    a.files.pop(path, None)  # newest last
                    a.files[path] = ts
        if not has_calls and ts:
            self._finish_turn(ts)

    def _event(self, ts: float, kind: EventKind, text: str) -> None:
        self.activity.recent.append(Event(ts, kind, text))


def _context_window(model_id: str, peak: int) -> int:
    """Known context window sizes for models Antigravity CLI serves; 0 if unknown."""
    lower = model_id.lower()
    if lower.startswith("gemini") or peak > 200_000:
        return 1_000_000
    if "claude" in lower:
        return 200_000
    return 0


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | str):
        return 0
    try:
        return max(int(value), 0)
    except ValueError:
        return 0
