"""The `--json` snapshot format.

`schema_version` goes up when a field is removed or changes meaning. New
fields can appear without a version change.
"""

from __future__ import annotations

import json
import math
from typing import Any

from caseback.model import Session, Snapshot

SCHEMA_VERSION = 1


def session_json(s: Session) -> dict[str, Any]:
    d: dict[str, Any] = {
        "agent": s.agent,
        "agent_name": s.agent_name,
        "session_id": s.session_id,
        "pid": s.pid,
        "title": s.label,
        "cwd": s.cwd,
        "status": s.status.value,
        "reported_status": s.raw_status,
        "waiting_for": s.waiting_for.value if s.waiting_for else None,
        "alive": s.alive,
        "started_at": s.started_at,
        "status_since": s.status_since,
        "entrypoint": s.entrypoint,
        "agent_version": s.version,
        "update_installed": s.update or None,  # a newer version, if one is installed
        "read_only": s.read_only,  # in its agent's read-only mode
        "activity": None,
    }
    a = s.activity
    if a is not None:
        d["activity"] = {
            "model": a.model_id or a.model,
            "permission_mode": a.permission_mode,
            "git_branch": a.git_branch,
            "context_tokens": a.context_tokens,
            "peak_context_tokens": a.peak_context_tokens,
            "context_window": a.context_window or None,
            "compacts_at": a.compacts_at or None,
            "tokens": vars(a.tokens),
            "tools": dict(a.tools.most_common()),
            "errors": a.errors,
            "files_edited": list(reversed(a.files)),
            "turns": len(a.turn_durations_ms),
            "last_prompt": a.last_prompt,
            "last_prompt_at": a.last_prompt_at,
            "last_action": a.last_action,
            "last_written": a.last_written,
            "compactions": a.compactions,
            "cache_expires_at": a.cache_expires_at,
            "waiting_on": a.waiting_on,
            "agents_running": a.agents_running,
            "background_agents": a.background_agents,
            "subagents": [vars(sub) for sub in a.subagents],
            "recap": a.recap,
        }
    return d


def dumps(value: Any, indent: int | None = None) -> str:
    """JSON any reader takes: a number no JSON can hold (NaN, infinity: read from an
    agent's file) is null."""
    return json.dumps(_finite(value), indent=indent, allow_nan=False)


def _finite(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_finite(v) for v in value]
    return value


def snapshot_json(snap: Snapshot) -> str:
    return dumps(snapshot_dict(snap), indent=2)


def snapshot_dict(snap: Snapshot) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": snap.taken_at,
        "watching": snap.watching,
        "edit_overlaps": snap.edit_overlaps(),
        "sessions": [session_json(s) for s in snap.sessions],
        "usage_limits": [
            {
                "agent": lim.agent,
                "captured_at": lim.captured_at,
                "plan": lim.plan or None,
                "windows": [
                    {"label": w.label, "used_percent": w.used_percent, "resets_at": w.resets_at}
                    for w in lim.windows
                ],
            }
            for lim in snap.limits
        ],
        "problems": snap.problems,
    }
