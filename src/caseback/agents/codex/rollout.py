"""Incremental reader for a Codex CLI rollout file.

Codex writes each conversation to
`sessions/YYYY/MM/DD/rollout-<local time>-<conversation id>.jsonl`, one JSON
record per line, each `{"timestamp", "type", "payload"}`:

- `session_meta` first: the conversation id, folder, Codex version, git branch,
  and, for a sub-agent, the conversation that started it;
- `turn_context` at each turn: the model and approval policy;
- `event_msg`: a turn starting (`task_started`) and ending (`task_complete`,
  `turn_aborted`), your messages and its replies (`item_completed`, or
  `user_message` and `agent_message` in older files), and token counts with the
  plan's usage limits (`token_count`);
- `response_item`: what went to and came from the model, including tool calls
  (`function_call`, `custom_tool_call`, `local_shell_call`) and their outputs.

Approval prompts aren't explicit. Track shell requests until the corresponding
command finishes, its enclosing call returns, or the turn ends. The format is
Codex's own and undocumented (seen in Codex CLI 0.175); fields that aren't there are
skipped, and odd lines are ignored.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Any

from caseback.agents.io import (
    SPARK_HISTORY_MINUTES,
    JsonlTail,
    parse_timestamp,
    prune_sparkline,
)
from caseback.model import Activity, Event, EventKind, LimitWindow

Record = dict[str, Any]

_SHELL_TOOLS = frozenset({"shell", "exec_command", "container.exec", "local_shell", "unified_exec"})
_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)
_MOVE_TO = re.compile(r"^\*\*\* Move to: (.+)$", re.M)
_EXIT_CODE = re.compile(r"(?:Exit code|exit_code|Process exited with code)\W+(-?\d+)", re.I)
_TURN_ENDS = frozenset({"task_complete", "turn_aborted"})
# Codex's `exec` tool runs a script calling its other tools: `tools.exec_command({cmd: "…"})`.
# Read left to right, a `key: value` pair or a string literal at a time, so that text inside
# a string (a command, a patch) is never taken for one of the script's own fields.
_STRING = r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|`(?:[^`\\]|\\.)*`'
_JS_FIELD = re.compile(
    rf'(?P<key>[A-Za-z_$][\w$]*|"[A-Za-z_]\w*")\s*:\s*(?P<value>{_STRING}|true|false)'
    rf"|//[^\n]*|/\*.*?\*/|{_STRING}"  # comments and strings are skipped whole
    r"|\btools\.(?P<tool>[\w$]+)\s*\("
    rf"|(?<![\w.])store\s*\(\s*(?P<store>{_STRING})\s*,\s*(?P<body>{_STRING})?"
    rf"|(?<![\w.])eval\s*\(\s*load\s*\(\s*(?P<load>{_STRING})\s*\)\s*\)\s*\(",
    re.S,
)
_ESCALATING = frozenset(
    {("sandbox_permissions", "require_escalated"), ("with_escalated_permissions", True)}
)
# Codex's own limits; others (a model's own allowance, say) are left out
CODEX_LIMIT_IDS = frozenset({"codex", ""})


@dataclass(frozen=True)
class Meta:
    """What `session_meta` says about the conversation."""

    conversation_id: str = ""
    cwd: str = ""
    version: str = ""
    branch: str = ""
    parent: str = ""  # for a sub-agent, the conversation that started it
    source: str = ""  # "cli", "exec", "subagent", …
    started_at: float = 0.0


def _script_calls(script: str, helpers: set[str] | None = None) -> list[tuple[str, Record]]:
    """Group literal fields by tool invocation. Never run code from a rollout.

    Codex sometimes saves a shell wrapper as source text, then invokes it by
    name in later scripts. Only remember whether that wrapper asks permission.
    """
    out: list[tuple[str, Record]] = []
    fields: Record = {}
    for m in _JS_FIELD.finditer(script):
        if m["tool"]:
            fields = {}
            out.append((m["tool"], fields))
        elif m["store"] and helpers is not None:
            fields = {}
            key = _js_string(m["store"])
            body = _js_string(m["body"]) if m["body"] else None
            if key:
                helpers.discard(key)
                if body and "=>" in body and escalation("exec", body) is not None:
                    helpers.add(key)
        elif m["load"]:
            fields = {}
            if helpers and _js_string(m["load"]) in helpers:
                # No reliable way to resolve arbitrary JS arguments to a command.
                out.append(("exec_command", {"sandbox_permissions": "require_escalated"}))
        if m.group("key") is None:
            continue  # a string, comment or call on its own
        key, raw = m.group("key").strip('"'), m.group("value")
        value: object = raw == "true" if raw in ("true", "false") else _js_string(raw)
        if value is not None:
            fields[key] = value
    return out


def _js_string(literal: str) -> str | None:
    if literal.startswith('"'):
        try:
            text = json.loads(literal)
        except json.JSONDecodeError:
            return None
        return text if isinstance(text, str) else None
    return literal[1:-1]  # '…' or `…`: near enough for a summary


def scripted_commands(script: str) -> list[str]:
    """The shell commands an `exec` script runs, as far as can be read from it."""
    return [
        " ".join(value.split())
        for _, fields in _script_calls(script)
        if isinstance(value := fields.get("cmd"), str) and value.strip()
    ]


def escalation(name: str, args: object) -> str | None:
    """Why a shell call asks to run outside the sandbox ("" if it doesn't say), or None if
    it doesn't ask: Codex asks you before running such a command. Other tools' arguments,
    even ones named the same, aren't Codex's to ask about."""
    if isinstance(args, str) and name == "exec":
        for tool, fields in _script_calls(args):
            if tool in _SHELL_TOOLS and (why := escalation(tool, fields)) is not None:
                return why
        return None
    if not isinstance(args, dict) or name not in _SHELL_TOOLS:
        return None
    asks, why = False, ""
    for key, value in args.items():
        if isinstance(value, str | bool) and (key, value) in _ESCALATING:
            asks = asks or value is True or value == "require_escalated"
        elif key == "justification" and isinstance(value, str):
            why = why or value
    return why if asks else None


def summarize(name: str, args: object) -> str:
    """One line for a tool call: its name and the argument that says most."""
    detail = _detail(name, args)
    return f"{name}: {detail}" if detail else name


def _detail(name: str, args: object) -> str:
    if isinstance(args, str):  # a custom tool's input: a script, a patch
        return _script_detail(name, args)
    if not isinstance(args, dict):
        return ""
    command = args.get("cmd", args.get("command"))
    if isinstance(command, list) and all(isinstance(c, str) for c in command):
        # ["bash", "-lc", "npm test"] says "npm test"
        wrapped = len(command) >= 3 and command[1] in ("-lc", "-c")
        command = command[-1] if wrapped else " ".join(command)
    if isinstance(command, str) and command:
        return " ".join(command.split())
    for key in ("path", "file_path", "query", "url", "pattern", "message", "task"):
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _script_detail(name: str, text: str) -> str:
    if name == "apply_patch":
        return ", ".join(_PATCH_FILE.findall(text))
    if name == "exec" and (commands := scripted_commands(text)):
        return " · ".join(commands)
    return text.strip().splitlines()[0] if text.strip() else ""


def limit_window(raw: object) -> LimitWindow | None:
    """One of the plan's usage windows, from `token_count`'s `rate_limits`."""
    if not isinstance(raw, dict):
        return None
    used, minutes = raw.get("used_percent"), raw.get("window_minutes")
    if not isinstance(used, int | float) or isinstance(used, bool):
        return None
    if not isinstance(minutes, int) or minutes <= 0:
        label = "?"
    elif minutes % 10080 == 0:
        label = "week" if minutes == 10080 else f"{minutes // 10080}w"
    elif minutes % 1440 == 0:
        label = f"{minutes // 1440}d"
    elif minutes % 60 == 0:
        label = f"{minutes // 60}h"
    else:
        label = f"{minutes}m"
    return LimitWindow(label, float(used), _num(raw.get("resets_at")))


@dataclass(frozen=True)
class _Shell:
    command: str
    asks: bool
    direct: bool


class Rollout:
    """Parser state for one rollout file, and the `Activity` it has built."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._tail = JsonlTail(path, on_reset=self._reset_state)
        self._reset_state()

    def _reset_state(self) -> None:
        self.activity = Activity()
        self.meta = Meta()
        self.title = ""  # the first thing you asked, until Codex names the conversation
        self.spawned: dict[str, tuple[str, str]] = {}  # child id -> role and assigned task
        self.turn_open = False
        self.turn_started = 0.0
        self.turn_ended = 0.0
        self.approval_policy = ""
        self.sandbox = ""  # its sandbox policy at the latest turn: "read-only", say
        self.limits: tuple[LimitWindow, ...] = ()
        self.limits_at = 0.0
        self.plan = ""
        self._pending: dict[str, str] = {}  # call id -> the call in one line
        self._commands: dict[str, list[_Shell]] = {}  # one exec can run several commands
        self._helpers: set[str] = set()  # names of stored wrappers in this rollout
        self._reported: set[str] = set()  # those whose command has been reported as run

    @property
    def waiting_call(self) -> str:
        """The newest call with no output yet, in one line: running, or waiting for you."""
        return next(reversed(self._pending.values()), "") if self._pending else ""

    @property
    def asking(self) -> str:
        """The newest call with a pending sandbox request, if any.

        An already approved command may look the same until it returns.
        """
        if self.turn_open and self.approval_policy != "never":
            for call_id in reversed(self._commands):
                for shell in self._commands[call_id]:
                    if shell.asks:
                        if shell.direct:
                            return self._pending[call_id]
                        return f"exec: {shell.command or 'shell command'}"
        return ""

    def update(self, now: float) -> None:
        self.feed(self._tail.read_lines())
        self.activity.waiting_on = self.waiting_call if self.turn_open else ""
        prune_sparkline(self.activity.tool_calls_per_minute, now, SPARK_HISTORY_MINUTES)

    def feed(self, lines: Iterable[bytes]) -> None:
        """Read these records, in order."""
        for raw in lines:
            try:
                record = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(record, dict) and isinstance(record.get("payload"), dict):
                # a record of a shape not seen before is skipped, not the ones after it
                with contextlib.suppress(TypeError, ValueError, AttributeError, KeyError):
                    self._ingest(record)

    def _ingest(self, d: Record) -> None:
        kind, p = d.get("type"), d["payload"]
        ts = parse_timestamp(d.get("timestamp")) if d.get("timestamp") else 0.0
        self.activity.last_written = max(self.activity.last_written, ts)
        if kind == "session_meta":
            self._meta(p)
        elif kind == "turn_context":
            model = p.get("model")
            if isinstance(model, str) and model:
                self.activity.model = self.activity.model_id = model
            sandbox = p.get("sandbox_policy")
            if isinstance(sandbox, dict):  # {"type": "read-only"}; older Codex: "mode"
                kind = sandbox.get("type", sandbox.get("mode"))
                self.sandbox = kind if isinstance(kind, str) else ""
            policy = p.get("approval_policy")
            if isinstance(policy, str):
                self.approval_policy = policy
                # Codex asks before acting outside its sandbox by default ("on-request")
                self.activity.permission_mode = "" if policy == "on-request" else policy
        elif kind == "event_msg":
            self._event_msg(p, ts)
        elif kind == "response_item":
            self._response_item(p, ts)

    def _meta(self, p: Record) -> None:
        source = p.get("source")
        parent = p.get("parent_thread_id")
        if isinstance(source, dict):  # {"subagent": {...}}, {"other": "..."}
            kind = next(iter(source), "")
            spawn = source.get("subagent")
            if isinstance(spawn, dict) and isinstance(spawn.get("thread_spawn"), dict):
                parent = parent or spawn["thread_spawn"].get("parent_thread_id")
            source = kind
        git = p["git"] if isinstance(p.get("git"), dict) else {}
        if self.meta.conversation_id:
            # written again later (resumed by a newer Codex, say): the conversation is
            # still the first one's, but the version and branch are now these
            self.meta = replace(
                self.meta,
                version=_str(p.get("cli_version")) or self.meta.version,
                branch=_str(git.get("branch")) or self.meta.branch,
            )
            self.activity.git_branch = self.meta.branch
            return
        self.meta = Meta(
            conversation_id=_str(p.get("id")) or _str(p.get("session_id")),
            cwd=_str(p.get("cwd")),
            version=_str(p.get("cli_version")),
            branch=_str(git.get("branch")),
            parent=_str(parent),
            source=_str(source),
            started_at=parse_timestamp(p.get("timestamp")) if p.get("timestamp") else 0.0,
        )
        self.activity.git_branch = self.meta.branch

    def _event_msg(self, p: Record, ts: float) -> None:
        kind = p.get("type")
        a = self.activity
        if kind == "collab_agent_spawn_end":
            child = _str(p.get("new_thread_id"))
            if child:
                self.spawned[child] = (_str(p.get("new_agent_role")), _str(p.get("prompt")))
        elif kind == "task_started":
            self.turn_open, self._pending, self._commands = True, {}, {}
            self._reported.clear()
            self.turn_started = _num(p.get("started_at")) or ts
            a.last_error = ""
            window = p.get("model_context_window")
            if isinstance(window, int) and window > 0:
                a.context_window = window
        elif kind in _TURN_ENDS:
            self.turn_open, self._pending, self._commands = False, {}, {}
            self._reported.clear()
            end = _num(p.get("completed_at")) or ts
            took = p.get("duration_ms")
            if isinstance(took, int) and took >= 0:
                a.turn_durations_ms.append(took)
            elif self.turn_started and end >= self.turn_started:
                a.turn_durations_ms.append(int((end - self.turn_started) * 1000))
            self.turn_ended = a.last_turn_end = end
            if kind == "turn_aborted":
                a.last_action = "stopped"
                # what it said on the way is no reply: an answer refused, or Esc pressed
                a.last_response = ""
                a.last_error = "its turn was stopped before it replied"
        elif kind == "item_completed" and isinstance(p.get("item"), dict):
            item = p["item"]
            text = _text(item.get("content"))
            if item.get("type") == "UserMessage":
                self._prompt(text, ts)
            elif item.get("type") == "AgentMessage":
                self._said(text, ts, reply=item.get("phase") != "commentary")
            elif item.get("type") == "CommandExecution":
                self._ran(item, ts)
        elif kind == "user_message":
            self._prompt(_str(p.get("message")), ts)
        elif kind == "agent_message":
            self._said(_str(p.get("message")), ts, reply=p.get("phase") != "commentary")
        elif kind == "token_count":
            self._tokens(p.get("info"), ts)
            self._limits(p.get("rate_limits"), ts)

    def _response_item(self, p: Record, ts: float) -> None:
        kind = p.get("type")
        if kind in ("function_call", "custom_tool_call", "local_shell_call"):
            name = _str(p.get("name")) or ("shell" if kind == "local_shell_call" else "tool")
            args: object = p.get("input") if kind == "custom_tool_call" else p.get("arguments")
            if kind == "local_shell_call" and isinstance(p.get("action"), dict):
                args = p["action"]
            if isinstance(args, str) and kind == "function_call":
                with contextlib.suppress(json.JSONDecodeError):
                    args = json.loads(args)
            self._call(_str(p.get("call_id")) or _str(p.get("id")), name, args, ts)
        elif kind in ("function_call_output", "custom_tool_call_output"):
            call_id = _str(p.get("call_id"))
            self._commands.pop(call_id, None)
            summary = self._pending.pop(call_id, "")
            if call_id in self._reported:  # its command's own record counted it
                self._reported.discard(call_id)
                return
            output = p.get("output")
            text = output if isinstance(output, str) else json.dumps(output)
            match = _EXIT_CODE.search(text[:2000])
            if summary and match and match.group(1) != "0":
                self.activity.failed(ts, summary)
                self._event(ts, "error", f"{summary} (exit {match.group(1)})")
        elif kind == "web_search_call":
            action = p.get("action")
            query = action.get("query") if isinstance(action, dict) else None
            self._count("web_search", f"web_search: {query}" if query else "web_search", ts)

    def _call(self, call_id: str, name: str, args: object, ts: float) -> None:
        summary = summarize(name, args)
        if name == "exec" and isinstance(args, str):
            self.activity.last_action = summary  # its commands are counted as they finish
            self._event(ts, "tool", summary)
        else:
            self._count(name, summary, ts)
        text = args if isinstance(args, str) else json.dumps(args)
        if call_id:
            self._pending[call_id] = summary
            calls = (
                _script_calls(args, self._helpers)
                if name == "exec" and isinstance(args, str)
                else [(name, args)]
            )
            commands = [
                _Shell(_detail(tool, fields), escalation(tool, fields) is not None, name != "exec")
                for tool, fields in calls
                if tool in _SHELL_TOOLS and isinstance(fields, dict)
            ]
            if commands:
                self._commands[call_id] = commands
        if "*** Begin Patch" in text and name != "apply_patch":
            args = text  # a patch applied from a script: its files were edited too
            name = "apply_patch"
        if name == "apply_patch" and isinstance(args, str):
            moved = _MOVE_TO.findall(args)
            for path in [*_PATCH_FILE.findall(args), *moved]:
                self.activity.files.pop(path.strip(), None)  # newest last
                self.activity.files[path.strip()] = ts

    def _finished_command(self, item: Record, command: object) -> str:
        """Return a direct call id for accounting, or "" for a script command.

        CommandExecution ids usually differ from the enclosing call id. Without
        an explicit link, only retire an unambiguous command. The call output
        will resolve duplicate or dynamically constructed commands.
        """
        linked = _str(item.get("call_id"))
        if not linked and _str(item.get("id")) in self._commands:
            linked = item["id"]
        text = " ".join(command.split()) if isinstance(command, str) else ""
        matches = [
            (cid, shell)
            for cid, commands in self._commands.items()
            if not linked or linked == cid
            for shell in commands
            if (text and shell.command == text)
            or (linked and len(commands) == 1 and not (text and shell.command))
        ]
        if len(matches) != 1:
            # Identical direct calls were counted at submission. Attribute
            # their results in order for accounting only, never for approval.
            if matches and all(shell.direct for _, shell in matches):
                return next((cid for cid, _ in matches if cid not in self._reported), "")
            return ""
        cid, shell = matches[0]
        self._commands[cid].remove(shell)
        if not self._commands[cid]:
            del self._commands[cid]
        return cid if shell.direct else ""

    def _ran(self, item: Record, ts: float) -> None:
        """A shell command that has finished, run directly or from an `exec` script."""
        command = item.get("command")
        if isinstance(command, list) and command and all(isinstance(c, str) for c in command):
            command = _detail("shell", {"command": command})
        if direct := self._finished_command(item, command):
            self._reported.add(direct)  # counted when the call was made
        else:
            self._count("shell", f"shell: {command}" if isinstance(command, str) else "shell", ts)
        code = item.get("exit_code")
        if (isinstance(code, int) and code != 0) or item.get("status") == "failed":
            self.activity.failed(ts, f"shell: {command}")
            self._event(ts, "error", f"shell: {command} (exit {code})")
        if self._pending:  # what it is on now, not the command that just finished
            self.activity.last_action = self.waiting_call

    def _count(self, name: str, summary: str, ts: float) -> None:
        a = self.activity
        a.tools["shell" if name in _SHELL_TOOLS else name] += 1
        if ts:
            a.tool_calls_per_minute[int(ts // 60)] += 1
        a.last_action = summary
        self._event(ts, "tool", summary)

    def _prompt(self, text: str, ts: float) -> None:
        text = text.strip()
        if not text:
            return
        a = self.activity
        a.last_prompt, a.last_prompt_at = text, ts
        self.title = self.title or " ".join(text.split())[:120]
        self._event(ts, "prompt", text)

    def _said(self, text: str, ts: float, *, reply: bool = True) -> None:
        """What it said; a `reply` unless it's commentary on the way to one."""
        text = text.strip()
        if text:
            self.activity.last_action = "said: " + " ".join(text.split())
            if reply:
                self.activity.set_response(text, ts)
            self._event(ts, "said", text)

    def _tokens(self, info: object, ts: float) -> None:
        if not isinstance(info, dict):
            return
        a = self.activity
        total, last = info.get("total_token_usage"), info.get("last_token_usage")
        if isinstance(total, dict):  # running totals for the conversation
            cached = _int(total.get("cached_input_tokens"))
            a.tokens.input = max(_int(total.get("input_tokens")) - cached, 0)
            a.tokens.cache_read = cached
            a.tokens.cache_write = _int(total.get("cache_write_input_tokens"))
            a.tokens.output = _int(total.get("output_tokens"))
        if isinstance(last, dict):  # the latest request: what's in context now
            a.context_tokens = _int(last.get("input_tokens"))
            a.peak_context_tokens = max(a.peak_context_tokens, a.context_tokens)
        window = info.get("model_context_window")
        if isinstance(window, int) and window > 0:
            a.context_window = window

    def _limits(self, raw: object, ts: float) -> None:
        if not isinstance(raw, dict):
            return
        if _str(raw.get("limit_id")) not in CODEX_LIMIT_IDS:
            return
        windows = [w for k in ("primary", "secondary") if (w := limit_window(raw.get(k)))]
        if windows:
            self.limits, self.limits_at = tuple(windows), ts
            plan = _str(raw.get("plan_type"))
            self.plan = (
                plan.replace("_", " ").title() if re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", plan) else ""
            )

    def _event(self, ts: float, kind: EventKind, text: str) -> None:
        self.activity.recent.append(Event(ts, kind, text))


# Codex compresses a rollout left alone for a week (`rollout-….jsonl.zst`), and back again
# when it is resumed. Python reads zstd from 3.14 (`compression.zstd`); before that, those
# conversations are left out of the past ones caseback lists.
COMPRESSED = ".zst"
try:
    _zstd: Any = importlib.import_module("compression.zstd")
    _ZSTD_ERRORS: tuple[type[Exception], ...] = (_zstd.ZstdError, EOFError)
except ImportError:
    _zstd, _ZSTD_ERRORS = None, ()
# what reading a rollout may raise (JSON and Unicode errors are ValueErrors)
READ_ERRORS: tuple[type[Exception], ...] = (OSError, ValueError, *_ZSTD_ERRORS)


def reads_compressed() -> bool:
    return _zstd is not None


def is_compressed(path: Path) -> bool:
    return path.name.endswith(COMPRESSED)


def open_rollout(path: Path) -> IO[bytes]:
    """A rollout to read from the start, compressed or not."""
    if not is_compressed(path):
        return path.open("rb")
    if _zstd is None:
        raise OSError(f"can't read {path.name} before Python 3.14")
    stream: IO[bytes] = _zstd.open(path, "rb")
    return stream


def read_meta(path: Path) -> Meta:
    """Just the `session_meta` at the top of a rollout, for listing past conversations."""
    try:
        with open_rollout(path) as fh:
            first = fh.readline(4 * 1024 * 1024)
        record = json.loads(first)
    except READ_ERRORS:
        return Meta()
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return Meta()
    reader = Rollout(path)
    payload = record.get("payload")
    if isinstance(payload, dict):
        reader._meta(payload)  # the same parsing, without reading on
    return reader.meta


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        c["text"] for c in content if isinstance(c, dict) and isinstance(c.get("text"), str)
    )


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _num(value: object) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)
