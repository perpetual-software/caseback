"""Past Claude Code conversations, for picking one up again.

Claude Code re-writes a conversation's title (`custom-title` when you named it,
`ai-title` otherwise) and its last prompt every so often, so the end of each
transcript is enough for those; the start gives the folder and the app it ran in. Only
the start and end of each file are read.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import BinaryIO

from caseback.agents.claude.sessions import AGENT_ID, DESKTOP_ENTRYPOINTS, encode_cwd
from caseback.model import Conversation

SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TAIL_BYTES = 128 * 1024
HEAD_BYTES = 4 * 1024 * 1024  # how far to look for the folder it began in
FIELD = rb'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"'  # a string field, found without parsing the line


def recent(projects: Path, limit: int, *, include_desktop: bool = False) -> list[Conversation]:
    try:
        stamped = []
        for path in projects.glob("*/*.jsonl"):  # sub-agents' transcripts sit deeper
            if SESSION_ID.fullmatch(path.stem):
                stamped.append((path.stat().st_mtime, path))
    except OSError:
        return []
    out = []
    for mtime, path in sorted(stamped, reverse=True):
        conversation = _read(path, mtime, include_desktop)
        if conversation is not None:
            out.append(conversation)
            if len(out) == limit:
                break
    return out


def _read(path: Path, mtime: float, include_desktop: bool) -> Conversation | None:
    custom = ai = prompt = ""
    try:
        with path.open("rb") as f:
            size = f.seek(0, 2)
            f.seek(max(size - TAIL_BYTES, 0))
            tail = f.read()
            f.seek(0)
            cwd, entrypoint = _beginning(f)
    except OSError:
        return None
    lines = tail.split(b"\n")
    if size > TAIL_BYTES:
        lines = lines[1:]  # the first is cut
    for d in _records(lines):
        kind = d.get("type")
        if kind == "custom-title":
            custom = str(d.get("customTitle") or custom)
        elif kind == "ai-title":
            ai = str(d.get("aiTitle") or ai)
        elif kind == "last-prompt":
            prompt = str(d.get("lastPrompt") or prompt)
    if entrypoint in DESKTOP_ENTRYPOINTS and not include_desktop:
        return None  # a desktop app's conversation: it picks it up itself
    if not cwd or encode_cwd(cwd) != path.parent.name:
        return None  # `claude --resume` looks for it under the folder it began in
    title = custom or ai or " ".join(prompt.split())[:80] or Path(cwd).name
    return Conversation(AGENT_ID, path.stem, title, cwd, mtime)


def _beginning(f: BinaryIO) -> tuple[str, str]:
    """The folder a conversation began in, and the app that began it.

    The first record that has them can come after a run of bookkeeping lines,
    and can itself be huge (a pasted image), so lines are searched, not parsed.
    """
    read = 0
    while read < HEAD_BYTES:
        line = f.readline()
        if not line:
            break
        read += len(line)
        cwd = _field(line, b"cwd")
        if cwd:
            return cwd, _field(line, b"entrypoint")
    return "", ""


def _field(line: bytes, name: bytes) -> str:
    m = re.search(FIELD % name, line)
    if not m:
        return ""
    try:
        value = json.loads(b'"' + m.group(1) + b'"')
    except ValueError:
        return ""
    return value if isinstance(value, str) else ""


def _records(lines: list[bytes]) -> list[dict[str, object]]:
    out = []
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out
