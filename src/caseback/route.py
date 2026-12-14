"""Deterministic provider and model routing from live usage, pace, and role preferences.

Given the installed adapters, a current `Snapshot`, and an optional `RoutingConfig`,
`route()` scores each eligible `(agent, model)` candidate and explains why one won.
Nothing here touches the network or invokes an LLM.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from caseback import learning
from caseback.agents.base import Agent, plain_model_id
from caseback.config import STRATEGIES, RoleCandidate, RoleConfig, RoutingConfig
from caseback.model import (
    STALE_LIMITS,
    LimitWindow,
    Session,
    Snapshot,
    Status,
    UsageLimits,
    runs_out_at,
)
from caseback.ui.text import duration

Which = Callable[[str], str | None]

SCHEMA_VERSION = 1  # of `caseback route --json`
NEUTRAL_HEADROOM = 50.0  # score when a provider reports no usage limits
STALE_HEADROOM = 25.0  # an old report is only an upper bound on what remains
ROLE_BONUS_TOP = 20.0
ROLE_BONUS_STEP = 6.0
HIGH_USAGE_PENALTY = 30.0
PACE_PENALTY = 25.0


@dataclass(frozen=True)
class RouteCandidate:
    """One scored provider/model setup."""

    agent: str
    agent_name: str
    model: str
    read_only: bool
    command: tuple[str, ...]
    env: tuple[str, ...]
    score: float
    rank: int
    exhausted: bool
    tightest_percent: float | None = None
    tightest_label: str = ""
    runs_out_at: float = 0.0
    resets_at: float = 0.0
    reason: str = ""
    plan: str = ""
    effort: str = ""
    estimate: learning.Estimate | None = None

    @property
    def label(self) -> str:
        model = f"{self.model}, {self.effort} effort" if self.effort else self.model
        name = f"{self.agent_name} ({model})" if model else self.agent_name
        return f"{name} · {self.plan}" if self.plan else name

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "agent_name": self.agent_name,
            "model": self.model or None,
            "effort": self.effort or None,
            "estimate": {
                "turns": self.estimate.remaining,
                "window": self.estimate.window,
                "samples": self.estimate.samples,
                "confidence": self.estimate.confidence,
                "percent_per_turn": round(self.estimate.percent, 3),
            }
            if self.estimate
            else None,
            "plan": self.plan or None,
            "read_only": self.read_only,
            "command": list(self.command),
            "score": round(self.score, 1),
            "exhausted": self.exhausted,
            "tightest_percent": self.tightest_percent,
            "tightest_label": self.tightest_label or None,
            "runs_out_at": self.runs_out_at or None,
            "resets_at": self.resets_at or None,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RouteDecision:
    """The router's pick, alternatives, rejected providers, and why."""

    role: str
    cwd: str
    read_only: bool
    selected: RouteCandidate | None
    alternatives: tuple[RouteCandidate, ...]
    rejected: tuple[RouteCandidate, ...]
    warm_session: Session | None
    reason: str
    strategy: str = "balanced"

    def to_dict(self) -> dict[str, Any]:
        warm = self.warm_session
        return {
            "schema_version": SCHEMA_VERSION,
            "strategy": self.strategy,
            "role": self.role,
            "cwd": self.cwd,
            "read_only": self.read_only,
            "reason": self.reason,
            "selected": self.selected.to_dict() if self.selected else None,
            "alternatives": [c.to_dict() for c in self.alternatives],
            "rejected": [c.to_dict() for c in self.rejected],
            "warm_session": (
                {
                    "key": warm.key,
                    "agent": warm.agent,
                    "agent_name": warm.agent_name,
                    "label": warm.label,
                    "cache_expires_at": warm.activity.cache_expires_at if warm.activity else 0.0,
                }
                if warm is not None
                else None
            ),
        }


def route(
    agents: Sequence[Agent],
    snap: Snapshot,
    *,
    cwd: str,
    role: str = "default",
    strategy: str = "",
    source: str = "",
    history: learning.History | None = None,
    config: RoutingConfig | None = None,
    exclude_agents: Collection[str] = (),
    prefer_agent: str = "",
    prefer_model: str = "",
    read_only: bool | None = None,
    prompt: str = "",
    now: float | None = None,
    which: Which | None = None,
) -> RouteDecision:
    """Choose the best installed `(agent, model)` for `role` in `cwd` right now."""
    finder = shutil.which if which is None else which
    cfg = config or RoutingConfig()
    at = snap.taken_at if now is None else now
    project = cfg.project(source or cwd)
    strategy = strategy or project.strategy or cfg.strategy
    role_cfg = cfg.roles.get(role)
    effective_read_only = (
        (role_cfg.read_only if role_cfg else False) if read_only is None else read_only
    )

    def no_pick(reason: str) -> RouteDecision:
        return RouteDecision(role, cwd, effective_read_only, None, (), (), None, reason, strategy)

    if role_cfg is None:  # never another role's providers, or its write access, by a typo
        return no_pick(f"unknown role {role!r} (roles: {', '.join(cfg.role_names())})")

    if strategy not in STRATEGIES:
        return no_pick(f"unknown strategy {strategy!r}")
    excluded = set(exclude_agents)
    blocked = {a.id for a in agents if not project.allows(a.id)}
    requested = prefer_agent or _model_owner(prefer_model)
    if requested and not project.allows(requested):
        return no_pick(f"{requested} is disabled for this project")
    excluded.update(blocked)
    by_id = {a.id: a for a in agents}
    limits_by_agent = {lim.agent: lim for lim in snap.limits}

    if prefer_model and not plain_model_id(prefer_model):
        return no_pick(f"invalid model id: {prefer_model!r}")
    conflict = model_conflict(prefer_model, prefer_agent, excluded)
    if conflict:
        return no_pick(conflict)

    specs = _candidate_specs(
        agents,
        role_cfg,
        cfg,
        excluded=excluded,
        prefer_agent=prefer_agent,
        prefer_model=prefer_model,
    )

    if project.prefer:
        specs.sort(key=lambda spec: spec.agent != project.prefer)
    eligible: list[RouteCandidate] = []
    rejected = [
        _rejected(a, "", effective_read_only, 0, "disabled for this project")
        for a in agents
        if a.id in blocked
    ]
    # ranked among the agents loaded, so the first of them reads as the role's first choice
    loaded = [(spec, agent) for spec in specs if (agent := by_id.get(spec.agent)) is not None]
    for rank, (spec, agent) in enumerate(loaded):
        if prompt and not getattr(agent, "accepts_prompt", False):
            rejected.append(
                _rejected(agent, spec.model, effective_read_only, rank,
                          "doesn't accept an initial prompt")
            )  # fmt: skip
            continue
        if effective_read_only and not getattr(agent, "supports_read_only", False):
            rejected.append(
                _rejected(agent, spec.model, False, rank, "doesn't support read-only mode")
            )
            continue
        if prefer_model and not getattr(agent, "chooses_model", False):
            rejected.append(
                _rejected(agent, "", effective_read_only, rank, "doesn't support choosing a model")
            )
            continue
        provider = cfg.provider(agent.id)
        model = (spec.model or provider.model) if getattr(agent, "chooses_model", False) else ""
        if model and not plain_model_id(model):
            model = ""
        try:
            command = _build_command(
                agent, cwd, model=model, prompt=prompt, read_only=effective_read_only
            )
            effort = provider.effort if model and model == provider.model else ""
            if command and effort:
                option = getattr(agent, "effort_option", "")
                if not option:
                    rejected.append(
                        _rejected(
                            agent,
                            model,
                            effective_read_only,
                            rank,
                            "doesn't support setting effort",
                        )
                    )
                    continue
                # Keep the option before any prompt or end-of-options marker.
                command = [command[0], option.format(effort=effort), *command[1:]]
        except Exception as exc:  # a plugin's bug must not take the live view down
            rejected.append(
                _rejected(
                    agent, model, effective_read_only, rank, f"couldn't build its command: {exc}"
                )
            )
            continue
        if not command:
            continue
        if finder(command[0]) is None:
            rejected.append(
                RouteCandidate(
                    agent=agent.id,
                    agent_name=agent.name,
                    model=model,
                    read_only=effective_read_only,
                    command=tuple(command),
                    env=agent.env,
                    score=-1000.0,
                    rank=rank,
                    exhausted=False,
                    reason=f"{command[0]} not on PATH",
                )
            )
            continue

        limits = limits_by_agent.get(agent.id)
        cand = _score_candidate(
            agent=agent,
            model=model,
            read_only=effective_read_only,
            command=tuple(command),
            rank=rank,
            limits=limits,
            capacity=provider.capacity,
            high_usage=cfg.high_usage_percent,
            now=at,
        )
        cand = replace(cand, plan=provider.plan or (limits.plan if limits else ""), effort=effort)
        if cand.exhausted:
            rejected.append(cand)
        else:
            estimate = (
                history.estimate(limits, model, effort, role, at)
                if cfg.learn and history and limits
                else None
            )
            eligible.append(replace(cand, estimate=estimate))

    # Economy's large adjustment would otherwise reward whichever provider was
    # measured first. Still show estimates while its peers are gathering samples.
    comparable = {
        c.agent
        for c in eligible
        if (lim := limits_by_agent.get(c.agent))
        and learning.fresh(lim, at)
        and c.tightest_percent is not None
        and c.tightest_percent < cfg.high_usage_percent
        and not c.runs_out_at
    }
    compare_turns = len(comparable) >= 2 and all(
        c.estimate for c in eligible if c.agent in comparable
    )
    eligible = [
        _strategy(
            c,
            strategy,
            limits_by_agent.get(c.agent),
            now=at,
            safe=c.agent in comparable,
            compare_turns=compare_turns,
            preferred=project.prefer == c.agent,
        )
        for c in eligible
    ]
    eligible.sort(key=lambda c: (-c.score, c.rank, c.agent))
    selected = eligible[0] if eligible else None
    alternatives = tuple(eligible[1:])
    warm = (
        _warm_session(snap.sessions, cwd=cwd, excluded=excluded, prefer_agent=prefer_agent, now=at)
        if cfg.show_warm_session
        else None
    )
    reason = _explain(
        role, selected, alternatives, rejected, at, as_asked=bool(prefer_agent or prefer_model)
    )
    return RouteDecision(
        role=role,
        cwd=cwd,
        read_only=effective_read_only,
        selected=selected,
        alternatives=alternatives,
        rejected=tuple(rejected),
        warm_session=warm,
        reason=reason,
        strategy=strategy,
    )


def _strategy(
    c: RouteCandidate,
    strategy: str,
    limits: UsageLimits | None,
    *,
    safe: bool,
    compare_turns: bool,
    now: float,
    preferred: bool,
) -> RouteCandidate:
    """Change the balance between preference and headroom only for viable options."""
    estimate = c.estimate
    score = c.score
    notes = [c.reason]
    if preferred:
        notes.append("project preference")
        if safe:
            score += 15
    if estimate:
        notes.insert(
            0,
            f"~{estimate.remaining} turns on {estimate.window} "
            f"({estimate.samples} samples, {estimate.confidence} confidence)",
        )
    if strategy == "economy":
        score -= max(ROLE_BONUS_TOP - ROLE_BONUS_STEP * c.rank, 0)
        notes.append("economy")
    if safe:
        if strategy == "quality":
            score += max(3 - c.rank, 0) * 30
            notes.append("quality by role order")
        elif strategy == "reset" and limits:
            windows = [w for w in _active_windows(limits, now) if w.resets_at > now]
            if windows:
                soon = min(windows, key=lambda w: w.resets_at)
                hours = (soon.resets_at - now) / 3600
                if hours < 5:
                    score += (5 - hours) * 10
                    notes.append(f"{soon.label} resets in {duration(hours * 3600)}")
        elif estimate and (strategy == "balanced" or (strategy == "economy" and compare_turns)):
            # Bound the influence of a noisy estimate, even on very large plans.
            scale = 45 if strategy == "economy" else 10
            score += scale * (estimate.remaining - 5) / (estimate.remaining + 5)
    return replace(c, score=score, reason=", ".join(notes))


def _rejected(agent: Agent, model: str, read_only: bool, rank: int, reason: str) -> RouteCandidate:
    return RouteCandidate(
        agent=agent.id,
        agent_name=agent.name,
        model=model,
        read_only=read_only,
        command=(),
        env=agent.env,
        score=-1000.0,
        rank=rank,
        exhausted=False,
        reason=reason,
    )


def _build_command(
    agent: Agent,
    cwd: str,
    *,
    model: str,
    prompt: str,
    read_only: bool,
) -> list[str] | None:
    """Call `agent.start_with(...)` passing prompt/read_only when requested."""
    if not prompt and not read_only:
        return agent.start_with(cwd, model=model)
    return agent.start_with(cwd, model=model, prompt=prompt, read_only=read_only)


BUILTIN_AGENTS = frozenset({"claude", "codex", "antigravity"})  # whose model names are known


def model_conflict(model: str, agent: str, excluded: Collection[str]) -> str:
    """Why `model` can't be had from `agent` (or with `excluded` left out), or ""."""
    owner = _model_owner(model) if model else ""
    if owner and agent in BUILTIN_AGENTS and agent != owner:
        return f"{model} is a {owner} model, not {agent}'s"
    if owner and not agent and owner in excluded:
        return f"{model} is a {owner} model, and {owner} is excluded"
    return ""


def _model_owner(model: str) -> str:
    """Best-guess agent id for a model name when `--agent` wasn't given."""
    low = model.lower()
    if low in ("opus", "sonnet", "haiku", "fable") or low.startswith("claude"):
        return "claude"
    if low.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "codex"
    if low.startswith("gemini"):
        return "antigravity"
    return ""


def _model_ids(agent: Agent) -> set[str]:
    try:
        return {m.id for m in agent.models()}
    except Exception:  # as if it listed none: a plugin's bug must not stop routing
        return set()


def _candidate_specs(
    agents: Sequence[Agent],
    role_cfg: RoleConfig,
    cfg: RoutingConfig,
    *,
    excluded: set[str],
    prefer_agent: str,
    prefer_model: str,
) -> list[RoleCandidate]:
    if prefer_agent:
        if prefer_agent in excluded:
            return []
        model = prefer_model
        if not model:
            match = next((c.model for c in role_cfg.candidates if c.agent == prefer_agent), "")
            model = match
        return [RoleCandidate(prefer_agent, model)]

    seen: set[str] = set()
    specs: list[RoleCandidate] = []
    for cand in role_cfg.candidates:
        if cand.agent not in excluded and cand.agent not in seen:
            seen.add(cand.agent)
            specs.append(cand)
    for agent_id in cfg.default_order:
        if agent_id not in excluded and agent_id not in seen:
            seen.add(agent_id)
            specs.append(RoleCandidate(agent_id))
    for agent in agents:
        if agent.id not in excluded and agent.id not in seen:
            seen.add(agent.id)
            specs.append(RoleCandidate(agent.id))

    if not prefer_model:
        return specs

    by_id = {a.id: a for a in agents}
    # prefer agents whose own model list includes `prefer_model`, else well-known prefix owner
    listed = [
        RoleCandidate(s.agent, prefer_model)
        for s in specs
        if (a := by_id.get(s.agent)) is not None and prefer_model in _model_ids(a)
    ]
    if listed:
        return listed
    owner = _model_owner(prefer_model)
    if owner and owner not in excluded and owner in by_id:
        return [RoleCandidate(owner, prefer_model)]
    return [RoleCandidate(s.agent, prefer_model) for s in specs]


def _score_candidate(
    *,
    agent: Agent,
    model: str,
    read_only: bool,
    command: tuple[str, ...],
    rank: int,
    limits: UsageLimits | None,
    capacity: float,
    high_usage: float,
    now: float,
) -> RouteCandidate:
    windows = _active_windows(limits, now)
    exhausted = [w for w in windows if w.used_percent >= 100.0]
    if exhausted:
        # Every exhausted window must reset before this provider can take work.
        blocking = next((w for w in exhausted if not w.resets_at), None)
        if blocking is None:
            blocking = max(exhausted, key=lambda w: w.resets_at)
        reset_note = (
            f", resets in {duration(blocking.resets_at - now)}" if blocking.resets_at > now else ""
        )
        return RouteCandidate(
            agent=agent.id,
            agent_name=agent.name,
            model=model,
            read_only=read_only,
            command=command,
            env=agent.env,
            score=-500.0,
            rank=rank,
            exhausted=True,
            tightest_percent=blocking.used_percent,
            tightest_label=blocking.label,
            resets_at=blocking.resets_at,
            reason=f"exhausted ({blocking.label}{reset_note})",
        )

    role_bonus = max(ROLE_BONUS_TOP - ROLE_BONUS_STEP * rank, 0.0)
    if not windows or limits is None:
        return RouteCandidate(
            agent=agent.id,
            agent_name=agent.name,
            model=model,
            read_only=read_only,
            command=command,
            env=agent.env,
            score=NEUTRAL_HEADROOM + role_bonus,
            rank=rank,
            exhausted=False,
            reason="usage unknown",
        )

    tightest = max(windows, key=lambda w: w.used_percent)
    forecasts = [(at, w) for w in windows if (at := runs_out_at(w, limits.captured_at, now)) > 0]
    forecast_at = min((at for at, _ in forecasts), default=0.0)

    headroom = 100.0 - tightest.used_percent
    age = now - limits.captured_at
    stale = limits.captured_at <= 0 or age > STALE_LIMITS
    # Never boost an old, nearly exhausted or fast-burning allowance.
    weight = capacity
    if stale or tightest.used_percent >= high_usage or forecast_at:
        weight = min(weight, 1.0)
    score = min(STALE_HEADROOM if stale else 100.0, headroom * weight) + role_bonus
    if tightest.used_percent >= high_usage:
        score -= HIGH_USAGE_PENALTY
    if forecast_at > 0:
        score -= PACE_PENALTY

    summary = f"{tightest.label} {tightest.used_percent:.0f}%"
    if forecast_at > 0:
        summary += f" (runs out in ~{duration(forecast_at - now)})"
    elif tightest.used_percent >= high_usage:
        summary += " (high)"
    if weight != 1:
        summary += f", capacity ×{weight:g}"
    if limits.captured_at <= 0:
        summary += ", age unknown"
    elif stale:
        summary += f", as of {duration(age)} ago"

    return RouteCandidate(
        agent=agent.id,
        agent_name=agent.name,
        model=model,
        read_only=read_only,
        command=command,
        env=agent.env,
        score=score,
        rank=rank,
        exhausted=False,
        tightest_percent=tightest.used_percent,
        tightest_label=tightest.label,
        runs_out_at=forecast_at,
        resets_at=tightest.resets_at,
        reason=summary,
    )


def _active_windows(limits: UsageLimits | None, now: float) -> list[LimitWindow]:
    if limits is None:
        return []
    raw = limits.alert_windows or limits.windows
    return [w for w in raw if not w.resets_at or w.resets_at > now]


def _warm_session(
    sessions: Sequence[Session],
    *,
    cwd: str,
    excluded: set[str],
    prefer_agent: str,
    now: float,
) -> Session | None:
    try:
        target = Path(cwd).resolve()
    except OSError:
        target = Path(cwd)
    warm: list[tuple[float, Session]] = []
    for s in sessions:
        if not s.alive or s.status is not Status.IDLE or s.agent in excluded:
            continue
        if prefer_agent and s.agent != prefer_agent:
            continue
        if s.activity is None or s.activity.cache_expires_at <= now:
            continue
        try:
            same = Path(s.cwd).resolve() == target
        except OSError:
            same = s.cwd == cwd
        if same:
            warm.append((s.activity.cache_expires_at, s))
    if not warm:
        return None
    warm.sort(key=lambda item: -item[0])
    return warm[0][1]


def _explain_none(rejected: list[RouteCandidate], now: float) -> str:
    exhausted = [c for c in rejected if c.exhausted]
    if exhausted:
        soonest = min(
            (c for c in exhausted if c.resets_at > now),
            key=lambda c: c.resets_at,
            default=exhausted[0],
        )
        if soonest.resets_at > now:
            wait = duration(soonest.resets_at - now)
            return f"all eligible providers exhausted ({soonest.agent_name} resets in {wait})"
        return "all eligible providers exhausted"
    if rejected:
        missing = ", ".join(f"{c.agent_name} ({c.reason})" for c in rejected[:3])
        more = f", and {len(rejected) - 3} more" if len(rejected) > 3 else ""
        return f"no eligible provider available: {missing}{more}"
    return "no agent here can take it: none is installed, or all are excluded (see caseback agents)"


def _explain(
    role: str,
    selected: RouteCandidate | None,
    alternatives: tuple[RouteCandidate, ...],
    rejected: list[RouteCandidate],
    now: float,
    *,
    as_asked: bool = False,
) -> str:
    if selected is None:
        return _explain_none(rejected, now)
    skipped = [c for c in (*alternatives, *rejected) if c.rank < selected.rank]
    if skipped:
        top = min(skipped, key=lambda c: c.rank)
        first = "" if as_asked else f", first choice for {role}"
        return f"{selected.label} — {selected.reason}; skipped {top.label}{first}: {top.reason}"
    if as_asked:
        return f"{selected.label} — as asked, {selected.reason}"
    if role != "default":
        return f"{selected.label} — preferred for {role}, {selected.reason}"
    return f"{selected.label} — {selected.reason}"
