"""Optional read-only configuration: routing tasks across providers, and `caseback send`.

Read from `${XDG_CONFIG_HOME:-~/.config}/caseback/config.toml`. Missing files or
invalid entries fall back cleanly to built-in defaults so the dashboard never fails.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from caseback.agents.base import AGENT_ID, plain_model_id

ROLE_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
DEFAULT_ORDER: tuple[str, ...] = ("claude", "codex", "antigravity")


@dataclass(frozen=True)
class RoleCandidate:
    """One preferred provider (and optional model) for a role."""

    agent: str
    model: str = ""


@dataclass(frozen=True)
class RoleConfig:
    """Routing preferences for one task role (`code`, `review`, `explore`, `plan`, ...)."""

    candidates: tuple[RoleCandidate, ...]
    read_only: bool = False


BUILTIN_ROLES: dict[str, RoleConfig] = {
    "default": RoleConfig(
        candidates=(
            RoleCandidate("claude", "sonnet"),
            RoleCandidate("codex"),
            RoleCandidate("antigravity"),
        ),
        read_only=False,
    ),
    "code": RoleConfig(
        candidates=(
            RoleCandidate("claude", "opus"),
            RoleCandidate("codex"),
            RoleCandidate("antigravity"),
        ),
        read_only=False,
    ),
    "review": RoleConfig(
        candidates=(
            RoleCandidate("codex"),
            RoleCandidate("claude", "opus"),
            RoleCandidate("antigravity"),
        ),
        read_only=True,
    ),
    "explore": RoleConfig(
        candidates=(
            RoleCandidate("antigravity"),
            RoleCandidate("claude", "sonnet"),
            RoleCandidate("codex"),
        ),
        read_only=True,
    ),
    "plan": RoleConfig(
        candidates=(
            RoleCandidate("claude", "opus"),
            RoleCandidate("antigravity"),
            RoleCandidate("codex"),
        ),
        read_only=True,
    ),
}


@dataclass(frozen=True)
class ProviderConfig:
    """User-supplied subscription label, preferred model and relative capacity."""

    plan: str = ""
    model: str = ""
    capacity: float = 1.0
    effort: str = ""


@dataclass(frozen=True)
class Project:
    allow: tuple[str, ...] | None = None
    prefer: str = ""
    strategy: str = ""

    def allows(self, agent: str) -> bool:
        return self.allow is None or agent in self.allow


STRATEGIES = ("balanced", "quality", "economy", "reset")
MAX_TEAM_AGENTS = 16


@dataclass(frozen=True)
class TeamsConfig:
    """Opt-in multi-provider team delegation settings (`[teams]`)."""

    enabled: bool = False
    max_agents: int = 4
    max_depth: int = 1
    cross_provider: bool = True
    approve_read_only: bool = False
    approve_writes: bool = True
    require_worktrees: bool = True
    worktree_root: str = ""


@dataclass(frozen=True)
class RoutingConfig:
    high_usage_percent: float = 80.0
    show_warm_session: bool = True
    default_order: tuple[str, ...] = DEFAULT_ORDER
    roles: dict[str, RoleConfig] = field(default_factory=lambda: dict(BUILTIN_ROLES))
    # `caseback send` may type a message into a running session: off unless you say so
    send_enabled: bool = False
    send_history: bool = False
    # what in config.toml was ignored, and why, for the user to be told
    warnings: tuple[str, ...] = ()

    providers: dict[str, ProviderConfig] = field(default_factory=dict)

    strategy: str = "balanced"
    learn: bool = False
    projects: dict[Path, Project] = field(default_factory=dict)
    teams: TeamsConfig = field(default_factory=TeamsConfig)

    def project(self, cwd: str) -> Project:
        """Closest configured folder wins. Resolve symlinks before matching."""
        if self.projects:
            try:
                here = Path(cwd).resolve()
            except (OSError, RuntimeError, ValueError):
                return Project(allow=())
            for folder in (here, *here.parents):
                if folder in self.projects:
                    return self.projects[folder]
        return Project()

    def provider(self, agent: str) -> ProviderConfig:
        return self.providers.get(agent, ProviderConfig())

    def role_names(self) -> tuple[str, ...]:
        """Role names for pickers, built-ins first in a predictable order."""
        ordered = [name for name in BUILTIN_ROLES if name in self.roles]
        ordered += sorted(name for name in self.roles if name not in BUILTIN_ROLES)
        return tuple(ordered)


def config_path() -> Path:
    """`${XDG_CONFIG_HOME:-~/.config}/caseback/config.toml`."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "caseback" / "config.toml"


ROUTING_KEYS = frozenset(
    {"high_usage_percent", "show_warm_session", "default_order", "strategy", "learn"}
)
ROLE_KEYS = frozenset({"candidates", "read_only"})
SEND_KEYS = frozenset({"enabled", "history"})
TEAMS_KEYS = frozenset(
    {
        "enabled",
        "max_agents",
        "max_depth",
        "cross_provider",
        "approve_read_only",
        "approve_writes",
        "require_worktrees",
        "worktree_root",
    }
)


def load_config(path: Path | None = None) -> RoutingConfig:
    """Read `config.toml` if present. What can't be used is ignored in favour of the
    defaults, and said in `warnings`: the routing goes on, but the user is told."""
    target = config_path() if path is None else path
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return RoutingConfig()
    except (OSError, UnicodeDecodeError) as exc:
        return RoutingConfig(warnings=(f"can't read it ({exc}), so the defaults apply",))
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return RoutingConfig(warnings=(f"isn't valid TOML ({exc}), so the defaults apply",))

    warnings: list[str] = [
        f"unknown table or key {key!r} (expected [routing], [providers.<id>], "
        "[projects.<path>], [roles.<name>], [send] and [teams])"
        for key in raw
        if key not in ("routing", "roles", "send", "providers", "projects", "teams")
    ]
    routing = raw.get("routing", {})
    if not isinstance(routing, dict):
        warnings.append("routing should be a table: [routing]")
        routing = {}
    warnings += [f"[routing]: unknown key {key!r}" for key in routing if key not in ROUTING_KEYS]

    high = routing.get("high_usage_percent")
    usable = isinstance(high, int | float) and not isinstance(high, bool) and 0 < high <= 100
    if high is not None and not usable:
        warnings.append("[routing] high_usage_percent should be a number above 0, up to 100")
    high_usage = float(high) if usable and isinstance(high, int | float) else 80.0

    show_warm = routing.get("show_warm_session")
    if show_warm is not None and not isinstance(show_warm, bool):
        warnings.append("[routing] show_warm_session should be true or false")
    show_warm_session = show_warm if isinstance(show_warm, bool) else True

    order_raw = routing.get("default_order")
    order: tuple[str, ...] = ()
    if isinstance(order_raw, list):
        order = _agent_ids(order_raw, "[routing] default_order", warnings)
    elif order_raw is not None:
        warnings.append('[routing] default_order should be a list, such as ["codex", "claude"]')
    default_order = order or DEFAULT_ORDER

    providers = _providers(raw.get("providers", {}), warnings)
    # Apply user defaults before parsing explicit per-role choices.
    roles = {
        name: RoleConfig(
            tuple(
                RoleCandidate(c.agent, providers[c.agent].model)
                if c.agent in providers and providers[c.agent].model
                else c
                for c in role.candidates
            ),
            role.read_only,
        )
        for name, role in BUILTIN_ROLES.items()
    }
    roles_raw = raw.get("roles", {})
    if not isinstance(roles_raw, dict):
        warnings.append("roles should be tables: [roles.<name>]")
        roles_raw = {}
    for name, entry in roles_raw.items():
        if not ROLE_NAME.fullmatch(name):
            warnings.append(f"[roles.{name}]: a role's name is lowercase letters, digits, - or _")
            continue
        if not isinstance(entry, dict):
            warnings.append(f"roles.{name} should be a table: [roles.{name}]")
            continue
        parsed = _role_config(name, entry, roles.get(name), warnings)
        if parsed is not None:
            roles[name] = parsed

    strategy = routing.get("strategy", "balanced")
    if strategy not in STRATEGIES:
        warnings.append(f"[routing] strategy should be one of {', '.join(STRATEGIES)}")
        strategy = "balanced"
    learn = routing.get("learn", False)
    if not isinstance(learn, bool):
        warnings.append("[routing] learn should be true or false")
        learn = False
    enabled, history = _send_options(raw.get("send", {}), warnings)
    teams = _teams_options(raw.get("teams", {}), warnings)
    return RoutingConfig(
        high_usage_percent=high_usage,
        strategy=strategy,
        learn=learn,
        projects=_projects(raw.get("projects", {}), warnings),
        teams=teams,
        show_warm_session=show_warm_session,
        default_order=default_order,
        roles=roles,
        providers=providers,
        send_enabled=enabled,
        send_history=history,
        warnings=tuple(warnings),
    )


def _providers(raw: object, warnings: list[str]) -> dict[str, ProviderConfig]:
    if not isinstance(raw, dict):
        warnings.append("providers should be tables: [providers.<id>]")
        return {}
    providers = {}
    for agent, entry in raw.items():
        where = f"[providers.{agent}]"
        if not AGENT_ID.fullmatch(agent) or not isinstance(entry, dict):
            warnings.append(f"{where} needs a valid agent id and a table")
            continue
        for key in entry.keys() - {"plan", "model", "capacity", "effort"}:
            warnings.append(f"{where}: unknown key {key!r}")
        plan = entry.get("plan", "")
        if not isinstance(plan, str) or (plan and (not plan.isprintable() or len(plan) > 32)):
            warnings.append(f"{where} plan should be a short label (up to 32 characters)")
            plan = ""
        model = entry.get("model", "")
        if not isinstance(model, str) or (model and not plain_model_id(model)):
            warnings.append(f"{where} model should be a model id")
            model = ""
        effort = entry.get("effort", "")
        if effort not in ("", "low", "medium", "high"):
            warnings.append(f"{where} effort should be low, medium or high")
            effort = ""
        elif effort and not model:
            warnings.append(f"{where} effort requires a preferred model")
            effort = ""
        capacity = entry.get("capacity", 1.0)
        if (
            isinstance(capacity, bool)
            or not isinstance(capacity, int | float)
            or not 0 < capacity <= 10
        ):
            warnings.append(f"{where} capacity should be a number above 0, up to 10")
            capacity = 1.0
        providers[agent] = ProviderConfig(plan.strip(), model, float(capacity), effort)
    return providers


def _send_options(send: object, warnings: list[str]) -> tuple[bool, bool]:
    if not isinstance(send, dict):
        warnings.append("send should be a table: [send]")
        return False, False
    warnings += [f"[send]: unknown key {key!r}" for key in send if key not in SEND_KEYS]
    enabled = send.get("enabled", False)
    if not isinstance(enabled, bool):
        warnings.append("[send] enabled should be true or false, so caseback send stays off")
        return False, False
    history = send.get("history", False)
    if not isinstance(history, bool):
        warnings.append("[send] history should be true or false, so history stays off")
        history = False
    return enabled, history


def _agent_ids(values: list[object], where: str, warnings: list[str]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not (isinstance(item, str) and AGENT_ID.fullmatch(item)):
            warnings.append(f"{where}: {item!r} isn't an agent id")
        elif item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _role_config(
    name: str, entry: dict[str, object], fallback: RoleConfig | None, warnings: list[str]
) -> RoleConfig | None:
    where = f"[roles.{name}]"
    warnings += [f"{where}: unknown key {key!r}" for key in entry if key not in ROLE_KEYS]
    read_only_raw = entry.get("read_only")
    if read_only_raw is not None and not isinstance(read_only_raw, bool):
        warnings.append(f"{where} read_only should be true or false")
    read_only = (
        read_only_raw
        if isinstance(read_only_raw, bool)
        else (fallback.read_only if fallback else False)
    )
    raw_candidates = entry.get("candidates")
    if raw_candidates is None and fallback is not None:
        return RoleConfig(fallback.candidates, read_only=read_only)
    if not isinstance(raw_candidates, list):
        warnings.append(f"{where} needs candidates: a list of agent ids, so it's left out")
        return None
    candidates: list[RoleCandidate] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_candidates:
        cand = _candidate(item)
        if cand is None:
            warnings.append(
                f'{where} candidates: {item!r} isn\'t "agent" or {{agent = "...", model = "..."}}'
            )
        elif (cand.agent, cand.model) not in seen:
            seen.add((cand.agent, cand.model))
            candidates.append(cand)
    if not candidates:
        warnings.append(f"{where} has no usable candidates, so it's left out")
        return None
    return RoleConfig(tuple(candidates), read_only=read_only)


def _candidate(item: object) -> RoleCandidate | None:
    if isinstance(item, str):
        return RoleCandidate(item) if AGENT_ID.fullmatch(item) else None
    if not isinstance(item, dict):
        return None
    agent = item.get("agent")
    model = item.get("model", "")
    if not (isinstance(agent, str) and AGENT_ID.fullmatch(agent)):
        return None
    if model is None:
        model = ""
    if not isinstance(model, str):
        return None
    if model and not plain_model_id(model):
        return None
    return RoleCandidate(agent, model)


def _projects(raw: object, warnings: list[str]) -> dict[Path, Project]:
    if not isinstance(raw, dict):
        warnings.append("projects should be tables keyed by absolute folder")
        return {}
    result = {}
    for name, entry in raw.items():
        where = f"[projects.{name!r}]"
        try:
            path = Path(name).expanduser()
            if not path.is_absolute() or not isinstance(entry, dict):
                raise ValueError
            path = path.resolve()
        except (OSError, ValueError, RuntimeError):
            warnings.append(f"{where} needs an absolute path or ~/folder and a table")
            continue
        for key in entry.keys() - {"allow", "prefer", "strategy"}:
            warnings.append(f"{where}: unknown key {key!r}")
        allowed = None
        if "allow" in entry:
            value = entry["allow"]
            if isinstance(value, list):
                allowed = _agent_ids(value, where, warnings)
            else:
                warnings.append(f"{where} allow should be a list, blocking all providers")
                allowed = ()
        prefer = entry.get("prefer", "")
        if not isinstance(prefer, str) or (prefer and not AGENT_ID.fullmatch(prefer)):
            warnings.append(f"{where} prefer should be an agent id")
            prefer = ""
        elif prefer and allowed is not None and prefer not in allowed:
            warnings.append(f"{where} prefer {prefer!r} is excluded by allow, ignoring prefer")
            prefer = ""
        strategy = entry.get("strategy", "")
        if (strategy and strategy not in STRATEGIES) or not isinstance(strategy, str):
            warnings.append(f"{where} unknown strategy")
            strategy = ""
        result[path] = Project(allowed, prefer, strategy)
    return result


def _teams_options(raw: object, warnings: list[str]) -> TeamsConfig:
    if not isinstance(raw, dict):
        warnings.append("teams should be a table: [teams]")
        return TeamsConfig()
    warnings += [f"[teams]: unknown key {key!r}" for key in raw if key not in TEAMS_KEYS]
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        warnings.append("[teams] enabled should be true or false, so teams stays off")
        return TeamsConfig()
    max_agents = raw.get("max_agents", 4)
    if (
        isinstance(max_agents, bool)
        or not isinstance(max_agents, int)
        or not 2 <= max_agents <= MAX_TEAM_AGENTS
    ):
        warnings.append(f"[teams] max_agents should be an integer from 2 to {MAX_TEAM_AGENTS}")
        max_agents = 4
    max_depth = raw.get("max_depth", 1)
    if isinstance(max_depth, bool) or max_depth != 1:
        warnings.append("[teams] max_depth must be 1 (only one level of delegation is supported)")
        max_depth = 1

    def flag(key: str, default: bool) -> bool:
        value = raw.get(key, default)
        if not isinstance(value, bool):
            warnings.append(f"[teams] {key} should be true or false")
            return default
        return value

    wt_raw = raw.get("worktree_root", "")
    worktree_root = ""
    if wt_raw:
        if isinstance(wt_raw, str):
            try:
                expanded = Path(wt_raw).expanduser()
                if not expanded.is_absolute():
                    raise ValueError
                worktree_root = str(expanded)
            except (OSError, ValueError, RuntimeError):
                warnings.append("[teams] worktree_root should be an absolute path or ~/folder")
        else:
            warnings.append("[teams] worktree_root should be an absolute path or ~/folder")

    return TeamsConfig(
        enabled=enabled,
        max_agents=max_agents,
        max_depth=max_depth,
        cross_provider=flag("cross_provider", True),
        approve_read_only=flag("approve_read_only", False),
        approve_writes=flag("approve_writes", True),
        require_worktrees=flag("require_worktrees", True),
        worktree_root=worktree_root,
    )
