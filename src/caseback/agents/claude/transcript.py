"""Incremental reader for Claude Code transcripts (`~/.claude/projects/<dir>/<session>.jsonl`).

The first read parses the whole file. Every later read parses only the bytes
appended since, so full-history totals stay cheap on multi-megabyte transcripts.

The format is Claude Code's internal one and is not documented. The parser
reads only the fields it needs, skips anything it does not recognise, and
never raises on odd input.

Sub-agents started in the background answer their tool call at once ("Async
agent launched") and report back later in a `<task-notification>`, which can
arrive as a user message, a queued command or a queue record. They are
counted from the launch until that notice, a stop request, the session's
process restarting, or `BACKGROUND_AGENT_TIMEOUT`, whichever comes first, so
a lost notice can never keep a session busy for good.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any

from caseback.agents.io import (
    SPARK_HISTORY_MINUTES,
    JsonlTail,
    parse_timestamp,
    prune_sparkline,
)
from caseback.model import Activity, Event, EventKind, Tokens
from caseback.ui.text import tokens

AGENT_TOOLS = frozenset({"Task", "Agent"})
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
STOP_TOOLS = frozenset({"TaskStop", "KillShell", "KillBash"})
QUESTION_TOOL = "AskUserQuestion"
PLAN_TOOL = "ExitPlanMode"
MAX_PLAN_CHARS = 65_536
INTERRUPTED = "[Request interrupted by user"  # "… for tool use]", too
BACKGROUND_AGENT_TIMEOUT = 6 * 3600  # no word from a background agent for this long: assume lost
_SEEN_MESSAGES = 256  # message ids remembered for de-duplicating usage
_RECAP_SUFFIX = re.compile(r"\s*\(disable recaps in /config\)\s*$")
_SUMMARY_KEYS = ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt")
_ASYNC_LAUNCH = "Async agent launched"
_AGENT_ID = re.compile(r"agentId:\s*([\w-]+)")
# only ever used to forget launches we know about, so text that merely quotes a
# notice can't add anything
_NOTICE = re.compile(rb"<task-notification>.*?<tool-use-id>([\w-]{1,100})</tool-use-id>")
# Claude Code wraps text pasted into its prompt over several lines in these tags
PASTED = "<pasted_content"
_PASTED_TAG = re.compile(r'</?pasted_content(?: id="[^"<>\n]{0,64}")?>')

Record = dict[str, Any]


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
    asks = _ask_text(name, tool_input)
    if asks:
        return f"{'asked' if name == QUESTION_TOOL else 'plan'}: {asks}"
    label = short_tool(name)
    if isinstance(tool_input, dict):
        for key in _SUMMARY_KEYS:
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                return f"{label}: {value}"
    return label


def _ask_text(name: str, tool_input: object) -> str:
    """The question asked, or the plan's first line, for the tools that ask the user."""
    if not isinstance(tool_input, dict):
        return ""
    if name == QUESTION_TOOL:
        questions = tool_input.get("questions")
        first = questions[0] if isinstance(questions, list) and questions else None
        question = first.get("question") if isinstance(first, dict) else None
        return question if isinstance(question, str) else ""
    plan = tool_input.get("plan") if name == PLAN_TOOL else None
    return plan_title(plan) if isinstance(plan, str) else ""


def _is_plan_file(path: str) -> bool:
    """Where plan mode keeps a plan: `<Claude Code's folder>/plans/<name>.md`."""
    p = Path(path)
    return p.suffix == ".md" and p.parent.name == "plans"


def plan_title(plan: str) -> str:
    """A plan's first line, without its heading marks."""
    lines = (line.strip("# ").strip() for line in plan.splitlines())
    return next((line for line in lines if line), "")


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
        self._tail = JsonlTail(path, on_reset=self._reset_state)
        self._reset_state()

    @property
    def offset(self) -> int:
        return self._tail.offset

    @offset.setter
    def offset(self, value: int) -> None:
        self._tail.offset = value

    def _reset_state(self) -> None:
        self.title = ""
        self.custom_title = ""
        self.activity = Activity()
        # tool_use id -> (tool name, what it waits on), for calls with no result yet
        self._pending: dict[str, tuple[str, str]] = {}
        # the plan file plan mode wrote this turn (`<config>/plans/<name>.md`), and what it
        # wrote there: Claude Code records the ExitPlanMode call only once it's answered
        self._plan_path = ""
        self._plan_written = ""
        self._last_response_msg_id = ""
        self.running_agents: dict[str, str] = {}  # running agent calls: tool id -> asked
        self.background_calls: frozenset[str] = frozenset()
        # tool_use id -> (launched at, agent id), for background sub-agents still working
        self._background: dict[str, tuple[float, str]] = {}
        # message id -> usage already counted (Claude Code repeats it on every content block)
        self._counted: OrderedDict[str, Tokens] = OrderedDict()

    @property
    def display_title(self) -> str:
        return self.custom_title or self.title

    @property
    def drafted_plan(self) -> str:
        """The plan plan mode wrote since the last prompt, as the file holds it now."""
        if not self._plan_path:
            return ""
        try:
            text = Path(self._plan_path).read_text(errors="replace")[:MAX_PLAN_CHARS]
        except OSError:
            text = self._plan_written
        return text.strip()

    @property
    def waiting_tool(self) -> str:
        """The tool of the newest call still waiting for its result, if any."""
        return next((n for n, _ in reversed(self._pending.values()) if n not in AGENT_TOOLS), "")

    # ── reading ─────────────────────────────────────────────────────────────
    def update(self, now: float, process_started: float = 0.0) -> None:
        """Parse whatever has been appended since the last call.

        `process_started` is when the session's current process began. Background
        agents launched before it died with the previous process.
        """
        self._read()
        self._derive(now, process_started)

    def _read(self) -> None:
        for raw in self._tail.read_lines():
            if b"<task-notification>" in raw:
                for tool_id in _NOTICE.findall(raw):
                    self._background.pop(tool_id.decode(), None)
            try:
                record = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(record, dict):
                self._ingest(record)

    def _derive(self, now: float, process_started: float) -> None:
        a = self.activity
        a.background_agents = sum(
            1
            for at, _ in self._background.values()
            if at >= process_started and now - at < BACKGROUND_AGENT_TIMEOUT
        )
        in_turn = {k: s for k, (name, s) in self._pending.items() if name in AGENT_TOOLS}
        a.agents_running = len(in_turn) + a.background_agents
        background = {
            tool_id: "" for tool_id, (at, _) in self._background.items()
            if at >= process_started and now - at < BACKGROUND_AGENT_TIMEOUT
        }  # fmt: skip
        self.running_agents = {**in_turn, **background}  # background ones: ""
        self.background_calls = frozenset(background)
        a.waiting_on = next(
            (s for name, s in reversed(self._pending.values()) if name not in AGENT_TOOLS), ""
        )
        prune_sparkline(a.tool_calls_per_minute, now, SPARK_HISTORY_MINUTES)

    # ── records ─────────────────────────────────────────────────────────────
    def _ingest(self, d: Record) -> None:
        kind = d.get("type")
        ts = parse_timestamp(d["timestamp"]) if d.get("timestamp") else 0.0
        a = self.activity
        a.last_written = max(a.last_written, ts)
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
        elif subtype == "compact_boundary":
            a.compactions += 1
            meta = d.get("compactMetadata")
            meta = meta if isinstance(meta, dict) else {}
            before, after = meta.get("preTokens"), meta.get("postTokens")
            how = "compacted" if meta.get("trigger") != "auto" else "compacted automatically"
            if isinstance(before, int) and isinstance(after, int) and before > after > 0:
                how += f": {tokens(before)} → {tokens(after)}"
            self._event(ts, "compact", how)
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
        synthetic = bool(d.get("isApiErrorMessage")) or message.get("model") == "<synthetic>"
        self._count_usage(message)
        if not side and not synthetic:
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
        texts: list[str] = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                name = str(block.get("name") or "tool")
                tool_input = block.get("input")
                summary = summarize_tool(name, tool_input)
                self._pending[str(block.get("id") or "")] = (
                    name,
                    _ask_text(name, tool_input) or summary,
                )
                if name in STOP_TOOLS and isinstance(tool_input, dict):
                    self._stopped(tool_input)
                if name in EDIT_TOOLS and isinstance(tool_input, dict):
                    path = tool_input.get("file_path") or tool_input.get("notebook_path")
                    if isinstance(path, str) and path:
                        a.files.pop(path, None)
                        a.files[path] = ts
                        # written in plan mode, by the session itself: a file named so
                        # in your repository, or a sub-agent's, is no plan to approve
                        if _is_plan_file(path) and a.permission_mode == "plan" and not side:
                            content = tool_input.get("content")
                            self._plan_path = path
                            self._plan_written = content if isinstance(content, str) else ""
                if name == PLAN_TOOL:
                    self._plan_path = self._plan_written = ""  # recorded: read from the call
                if not side:
                    a.tools[short_tool(name)] += 1
                    a.last_action = summary
                    self._event(ts, "tool", summary)
                    if ts:
                        a.tool_calls_per_minute[int(ts // 60)] += 1
                    if (
                        name == PLAN_TOOL
                        and isinstance(tool_input, dict)
                        and isinstance(tool_input.get("plan"), str)
                        and tool_input["plan"].strip()
                    ):
                        a.set_response(tool_input["plan"], ts)
            elif block.get("type") == "text" and not side:
                text = str(block.get("text") or "")
                if text.strip():
                    if synthetic:
                        a.last_error = text.strip()
                        a.last_response = ""
                        a.response_final = False
                        self._last_response_msg_id = ""
                        self._event(ts, "error", text.strip())
                    else:
                        a.last_action = "said: " + text
                        self._event(ts, "said", text)
                        texts.append(text.strip())
        msg_id = str(message.get("id") or "")
        end_turn = message.get("stop_reason") == "end_turn"
        if texts:
            a.set_response("\n\n".join(texts), ts, final=end_turn)
            self._last_response_msg_id = msg_id
        elif (
            not side
            and not synthetic
            and end_turn
            and msg_id
            and msg_id == self._last_response_msg_id
            and a.last_response
        ):
            a.response_final = True

    def _user(self, d: Record, message: Record, ts: float) -> None:
        a = self.activity
        side = bool(d.get("isSidechain"))
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tool_id = str(block.get("tool_use_id") or "")
            tool = self._pending.pop(tool_id, None)
            if tool and tool[0] in AGENT_TOOLS and not side:
                result = _text_of(block.get("content"))
                if result.lstrip().startswith(_ASYNC_LAUNCH):
                    found = _AGENT_ID.search(result)
                    self._background[tool_id] = (ts, found.group(1) if found else "")
            if block.get("is_error"):
                a.failed(ts, tool[1] if tool and not side else "")
                if not side:
                    label = short_tool(tool[0]) if tool else "tool"
                    self._event(ts, "error", f"{label}: {_text_of(block.get('content'))}")
        if (
            side
            or d.get("isMeta")
            or d.get("isCompactSummary")
            or d.get("isVisibleInTranscriptOnly")
        ):
            return  # the harness's own: a compaction's summary of the conversation, say
        text = _text_of(content)
        pasted = text.lstrip().startswith(PASTED)
        if pasted:  # what was pasted is the prompt, not the tags around it
            text = _PASTED_TAG.sub("", text).strip()
        # tool results, text the harness injects (<command-name>, …) and the marker an
        # interrupt leaves ("[Request interrupted by user]") are not prompts
        if (
            text.strip()
            and (pasted or not text.lstrip().startswith("<"))
            and not text.lstrip().startswith(INTERRUPTED)
        ):
            a.last_prompt = text  # a later `last-prompt` record, if any, has the final word
            a.last_prompt_at = ts
            a.last_error = ""  # an error belongs to the turn before; Codex's adapter does the same
            self._plan_path = self._plan_written = ""
            self._event(ts, "prompt", text)

    def _stopped(self, tool_input: Record) -> None:
        """A request to stop a background task: forget it if it is one of our agents."""
        ids = (tool_input.get(k) for k in ("task_id", "agent_id", "shell_id"))
        target = next((v for v in ids if isinstance(v, str) and v), "")
        if target:
            for tool_id, (_, agent_id) in list(self._background.items()):
                if agent_id == target:
                    del self._background[tool_id]

    def _event(self, ts: float, kind: EventKind, text: str) -> None:
        self.activity.recent.append(Event(ts, kind, text))
