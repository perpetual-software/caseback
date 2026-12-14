from __future__ import annotations

import json
from pathlib import Path

import pytest

from caseback.agents.antigravity import AntigravityCLI
from caseback.agents.base import Agent
from caseback.agents.claude import ClaudeCode
from caseback.agents.codex import CodexCLI
from caseback.config import RoleCandidate, RoleConfig, RoutingConfig
from caseback.model import (
    Activity,
    LimitWindow,
    ModelOption,
    Session,
    Snapshot,
    Status,
    UsageLimits,
)
from caseback.route import route

from conftest import NOW


class StubAgent(Agent):
    chooses_model = True
    accepts_prompt = True
    supports_read_only = True

    def __init__(self, agent_id: str, name: str, binary: str | None = None) -> None:
        super().__init__()
        self.id = agent_id
        self.name = name
        self._binary = binary or agent_id

    def available(self) -> bool:
        return True

    def sessions(self, now: float) -> list[Session]:
        return []

    def start_command(self, cwd: str) -> list[str] | None:
        return [self._binary]

    def start_with(
        self,
        cwd: str,
        *,
        model: str = "",
        name: str = "",
        prompt: str = "",
        read_only: bool = False,
    ) -> list[str] | None:
        cmd = [self._binary]
        if model:
            cmd.append(f"--model={model}")
        if read_only:
            cmd.append("--read-only")
        if prompt:
            cmd += ["--", prompt]
        return cmd


def agents_all() -> list[Agent]:
    return [ClaudeCode(), CodexCLI(), AntigravityCLI()]


def lim(
    agent: str, name: str, percent: float, *, label: str = "5h", resets_in: float = 7200
) -> UsageLimits:
    return UsageLimits(agent, name, NOW, (LimitWindow(label, percent, NOW + resets_in),))


def test_role_preference_wins_when_headroom_is_comfortable(tmp_path: Path) -> None:
    snap = Snapshot(
        NOW,
        limits=[
            lim("claude", "Claude Code", 25.0),
            lim("codex", "Codex CLI", 20.0),
            lim("antigravity", "Antigravity CLI", 20.0),
        ],
    )
    code = route(agents_all(), snap, cwd=str(tmp_path), role="code", which=lambda b: f"/bin/{b}")
    assert code.selected is not None
    assert (code.selected.agent, code.selected.model, code.read_only) == ("claude", "opus", False)
    assert "preferred for code" in code.reason

    review = route(
        agents_all(), snap, cwd=str(tmp_path), role="review", which=lambda b: f"/bin/{b}"
    )
    assert review.selected is not None
    assert (review.selected.agent, review.read_only) == ("codex", True)

    # explore prefers real AntigravityCLI (`id == "antigravity"`)
    explore = route(
        agents_all(), snap, cwd=str(tmp_path), role="explore", which=lambda b: f"/bin/{b}"
    )
    assert explore.selected is not None
    assert explore.selected.agent == "antigravity"
    # `--other-than antigravity` excludes it cleanly
    no_agy = route(
        agents_all(),
        snap,
        cwd=str(tmp_path),
        role="explore",
        exclude_agents=["antigravity"],
        which=lambda b: f"/bin/{b}",
    )
    assert no_agy.selected is not None
    assert no_agy.selected.agent != "antigravity"


def test_high_usage_and_fast_pace_shift_traffic_to_cooler_provider(tmp_path: Path) -> None:
    five_hours = 5 * 3600
    snap = Snapshot(
        NOW,
        limits=[
            UsageLimits(
                "claude",
                "Claude Code",
                NOW,
                (LimitWindow("5h", 88.0, NOW + five_hours - 2 * 3600),),
            ),
            lim("codex", "Codex CLI", 18.0),
            lim("antigravity", "Antigravity CLI", 60.0),
        ],
    )
    decision = route(
        agents_all(), snap, cwd=str(tmp_path), role="code", which=lambda b: f"/bin/{b}"
    )
    assert decision.selected is not None
    assert decision.selected.agent == "codex"
    assert "Codex CLI" in decision.reason
    assert "Claude Code" in decision.reason


def test_exhausted_provider_is_rejected_and_other_than_excludes_caller(tmp_path: Path) -> None:
    snap = Snapshot(
        NOW,
        limits=[
            lim("claude", "Claude Code", 100.0, resets_in=1800),
            lim("codex", "Codex CLI", 30.0),
            lim("antigravity", "Antigravity CLI", 25.0),
        ],
    )
    decision = route(
        agents_all(),
        snap,
        cwd=str(tmp_path),
        role="code",
        exclude_agents=["codex"],
        which=lambda b: f"/bin/{b}",
    )
    assert decision.selected is not None
    assert decision.selected.agent == "antigravity"
    assert [r.agent for r in decision.rejected] == ["claude"]
    assert "exhausted" in decision.rejected[0].reason


def test_all_exhausted_reports_soonest_reset(tmp_path: Path) -> None:
    snap = Snapshot(
        NOW,
        limits=[
            lim("claude", "Claude Code", 100.0, resets_in=3600),
            lim("codex", "Codex CLI", 100.0, resets_in=900),
        ],
    )
    decision = route(agents_all()[:2], snap, cwd=str(tmp_path), which=lambda b: f"/bin/{b}")
    assert decision.selected is None
    assert "all eligible providers exhausted" in decision.reason
    assert "Codex CLI resets in 15m" in decision.reason


def test_warm_idle_session_in_same_folder_is_surfaced(tmp_path: Path) -> None:
    warm = Session(
        "claude",
        "Claude Code",
        "sid-1",
        101,
        str(tmp_path),
        Status.IDLE,
        "idle",
        True,
        NOW - 600,
        NOW - 60,
        title="Fix the build",
        activity=Activity(cache_expires_at=NOW + 1800),
    )
    cold = Session(
        "codex",
        "Codex CLI",
        "sid-2",
        102,
        str(tmp_path),
        Status.IDLE,
        "idle",
        True,
        NOW - 600,
        NOW - 60,
        activity=Activity(cache_expires_at=NOW - 10),
    )
    snap = Snapshot(NOW, sessions=[warm, cold])
    decision = route(agents_all(), snap, cwd=str(tmp_path), which=lambda b: f"/bin/{b}")
    assert decision.warm_session is warm
    other = route(
        agents_all(),
        snap,
        cwd=str(tmp_path),
        exclude_agents=["claude"],
        which=lambda b: f"/bin/{b}",
    )
    assert other.warm_session is None


def test_missing_binaries_are_rejected_cleanly(tmp_path: Path) -> None:
    snap = Snapshot(NOW)
    cfg = RoutingConfig(
        roles={"default": RoleConfig((RoleCandidate("claude"), RoleCandidate("codex")))}
    )
    decision = route(
        agents_all()[:2],
        snap,
        cwd=str(tmp_path),
        config=cfg,
        which=lambda b: "/usr/bin/codex" if b == "codex" else None,
    )
    assert decision.selected is not None
    assert decision.selected.agent == "codex"
    assert [r.agent for r in decision.rejected] == ["claude"]


def test_model_flag_is_honoured_without_agent_and_invalid_model_rejected(tmp_path: Path) -> None:
    snap = Snapshot(NOW)
    by_alias = route(
        agents_all(), snap, cwd=str(tmp_path), prefer_model="opus", which=lambda b: f"/bin/{b}"
    )
    assert by_alias.selected is not None
    assert (by_alias.selected.agent, by_alias.selected.model) == ("claude", "opus")
    assert "--model=opus" in by_alias.selected.command

    by_prefix = route(
        agents_all(),
        snap,
        cwd=str(tmp_path),
        prefer_model="gpt-5.3-codex",
        which=lambda b: f"/bin/{b}",
    )
    assert by_prefix.selected is not None
    assert (by_prefix.selected.agent, by_prefix.selected.model) == ("codex", "gpt-5.3-codex")
    assert "--model=gpt-5.3-codex" in by_prefix.selected.command

    bad = route(
        agents_all(), snap, cwd=str(tmp_path), prefer_model="bad;rm", which=lambda b: f"/bin/{b}"
    )
    assert bad.selected is None
    assert "invalid model id" in bad.reason


def test_adapters_lacking_prompt_or_read_only_support_are_rejected(tmp_path: Path) -> None:
    class BasicPlugin(StubAgent):
        accepts_prompt = False
        supports_read_only = False

    plugin = BasicPlugin("plugin", "Plugin")
    no_prompt = route(
        [plugin], Snapshot(NOW), cwd=str(tmp_path), prompt="Do this", which=lambda b: f"/bin/{b}"
    )
    assert no_prompt.selected is None
    assert no_prompt.rejected[0].reason == "doesn't accept an initial prompt"

    no_ro = route(
        [plugin], Snapshot(NOW), cwd=str(tmp_path), read_only=True, which=lambda b: f"/bin/{b}"
    )
    assert no_ro.selected is None
    assert no_ro.rejected[0].read_only is False
    assert no_ro.rejected[0].reason == "doesn't support read-only mode"


def test_an_adapter_that_raises_is_rejected_with_its_error_not_a_crash(tmp_path: Path) -> None:
    # the live view routes on every redraw of the `a` box: a plugin's bug must show, not
    # take caseback down
    class Broken(StubAgent):
        def start_with(
            self,
            cwd: str,
            *,
            model: str = "",
            name: str = "",
            prompt: str = "",
            read_only: bool = False,
        ) -> list[str] | None:
            raise TypeError("real bug")

        def models(self) -> list[ModelOption]:
            raise RuntimeError("no list")

    decision = route(
        [Broken("broken", "Broken"), StubAgent("ok", "OK")],
        Snapshot(NOW),
        cwd=str(tmp_path),
        prompt="hello",
        prefer_model="m1",  # asks for its models too
        which=lambda b: f"/bin/{b}",
    )
    assert decision.selected is not None
    assert decision.selected.agent == "ok"
    [broken] = decision.rejected
    assert broken.reason == "couldn't build its command: real bug"


def test_route_cli_prints_json_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from caseback import cli

    monkeypatch.setattr(cli, "watched_agents", lambda args, home: (agents_all(), {}))
    monkeypatch.setattr("caseback.route.shutil.which", lambda b: f"/bin/{b}")
    code = cli.main(["route", "--role", "review", "--cwd", str(tmp_path), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["role"] == "review"
    assert payload["read_only"] is True
    assert payload["selected"]["agent"] == "codex"


def on_path(binary: str) -> str:
    return f"/bin/{binary}"


def test_an_unknown_role_picks_nothing_rather_than_the_default(tmp_path: Path) -> None:
    decision = route(agents_all(), Snapshot(NOW), cwd=str(tmp_path), role="reveiw", which=on_path)
    assert decision.selected is None
    assert decision.reason.startswith("unknown role 'reveiw' (roles: default, code, review")


@pytest.mark.parametrize(
    ("agent", "exclude", "said"),
    [
        ("codex", (), "opus is a claude model, not codex's"),
        ("", ("claude",), "opus is a claude model, and claude is excluded"),
    ],
)
def test_a_model_for_another_agent_is_refused(
    tmp_path: Path, agent: str, exclude: tuple[str, ...], said: str
) -> None:
    decision = route(
        agents_all(), Snapshot(NOW), cwd=str(tmp_path), prefer_agent=agent,
        prefer_model="opus", exclude_agents=exclude, which=on_path,
    )  # fmt: skip
    assert decision.selected is None
    assert decision.reason == said


def test_the_reason_names_what_was_skipped_and_why(tmp_path: Path) -> None:
    snap = Snapshot(
        NOW,
        limits=[lim("codex", "Codex CLI", 98.0), lim("claude", "Claude Code", 20.0)],
    )
    decision = route(agents_all(), snap, cwd=str(tmp_path), role="review", which=on_path)
    assert decision.selected is not None
    assert decision.selected.agent != "codex"
    assert "; skipped Codex CLI, first choice for review: 5h 98%" in decision.reason


def test_a_pick_made_by_model_isnt_called_the_roles_preference(tmp_path: Path) -> None:
    decision = route(
        agents_all(), Snapshot(NOW), cwd=str(tmp_path), role="review",
        prefer_model="sonnet", which=on_path,
    )  # fmt: skip
    assert decision.selected is not None
    assert "preferred for review" not in decision.reason
    assert "as asked" in decision.reason


def test_the_first_watched_agent_is_the_roles_first_choice(tmp_path: Path) -> None:
    # codex leads review, but isn't loaded: claude is then first among those watched
    decision = route([ClaudeCode()], Snapshot(NOW), cwd=str(tmp_path), role="review", which=on_path)
    assert decision.selected is not None
    assert decision.reason.startswith("Claude Code (opus) — preferred for review")


def test_no_pick_lists_every_reason_up_to_three(tmp_path: Path) -> None:
    stubs = [StubAgent(f"x{i}", f"X{i}") for i in range(5)]
    decision = route(stubs, Snapshot(NOW), cwd=str(tmp_path), which=lambda b: None)
    assert decision.reason.endswith(", and 2 more")


def test_with_no_agent_installed_it_says_where_to_look() -> None:
    decision = route([], Snapshot(NOW), cwd="/w", now=NOW)
    assert decision.selected is None
    assert "caseback agents" in decision.reason


def test_an_old_usage_reading_says_how_old_it_is(tmp_path: Path) -> None:
    # within a window usage only goes up: a reading from hours ago is likely low by now
    old = UsageLimits(
        "codex", "Codex CLI", NOW - 3 * 3600, (LimitWindow("week", 19.0, NOW + 86400),)
    )
    fresh = lim("claude", "Claude Code", 50.0, label="week", resets_in=86400)
    decision = route(
        [StubAgent("codex", "Codex CLI"), StubAgent("claude", "Claude Code")],
        Snapshot(NOW, limits=[old, fresh]),
        cwd=str(tmp_path),
        role="review",
        which=lambda b: f"/bin/{b}",
    )
    by_agent = {c.agent: c.reason for c in (decision.selected, *decision.alternatives) if c}
    assert by_agent["codex"] == "week 19%, as of 3h00m ago"
    assert by_agent["claude"] == "week 50%"  # read just now


@pytest.mark.parametrize("weekly_reset", [NOW + 86400, 0])
def test_all_exhausted_waits_for_every_blocking_window(tmp_path: Path, weekly_reset: float) -> None:
    windows = (LimitWindow("5h", 100, NOW + 900), LimitWindow("week", 100, weekly_reset))
    snap = Snapshot(
        NOW,
        limits=[
            UsageLimits("claude", "Claude Code", NOW, windows),
            lim("codex", "Codex CLI", 100, resets_in=3600),
        ],
    )
    decision = route(agents_all()[:2], snap, cwd=str(tmp_path), which=lambda b: f"/bin/{b}")
    assert "Codex CLI resets in 1h" in decision.reason
    assert next(c for c in decision.rejected if c.agent == "claude").resets_at == weekly_reset


def test_subscription_preferences_apply_to_fresh_capacity_and_specific_models(
    tmp_path: Path,
) -> None:
    from caseback.config import load_config

    path = tmp_path / "config.toml"
    path.write_text("""
[providers.claude]
plan = "Team"
capacity = 2
model = "haiku"

[roles.review]
candidates = [{agent = "claude", model = "opus"}]
""")
    cfg = load_config(path)
    assert not cfg.warnings
    agents = [ClaudeCode(), CodexCLI()]
    claude = lim("claude", "Claude Code", 60)
    codex = lim("codex", "Codex CLI", 35)
    snap = Snapshot(NOW, limits=[claude, codex])
    normal = route(agents, snap, cwd="/w", which=on_path)
    assert normal.selected
    assert normal.selected.agent == "codex"
    auto = route(agents, snap, cwd="/w", config=cfg, which=on_path)
    assert auto.selected
    assert auto.selected.command == ("claude", "--model=haiku")
    assert auto.selected.to_dict()["plan"] == "Team"
    assert "Team" in auto.reason
    assert "capacity ×2" in auto.reason
    review = route(agents, snap, cwd="/w", config=cfg, role="review", which=on_path)
    assert review.selected
    assert review.selected.model == "opus"
    assert review.selected.read_only
    manual = route(agents, snap, cwd="/w", config=cfg, prefer_model="sonnet", which=on_path)
    assert manual.selected
    assert manual.selected.model == "sonnet"


@pytest.mark.parametrize(("age", "used"), [(46 * 3600, 14), (0, 85), (0, 100)])
def test_capacity_never_boosts_old_or_high_usage(age: int, used: float) -> None:
    from caseback.config import ProviderConfig

    cfg = RoutingConfig(providers={"codex": ProviderConfig(capacity=10)})
    old = UsageLimits("codex", "Codex CLI", NOW - age, (LimitWindow("week", used, NOW + 86400),))
    fresh = lim("antigravity", "Antigravity CLI", 54, label="week", resets_in=2 * 86400)
    result = route(
        [CodexCLI(), AntigravityCLI()],
        Snapshot(NOW, limits=[old, fresh]),
        cwd="/w",
        config=cfg,
        role="review",
        which=on_path,
    )
    assert result.selected
    assert result.selected.agent == "antigravity"
    assert bool(result.rejected) == (used == 100)
    assert "capacity ×10" not in result.reason


@pytest.mark.parametrize(
    ("agent_id", "model", "option"),
    [
        ("claude", "claude-opus-5-5", "--effort=high"),
        ("codex", "gpt-6.3-astra", '--config=model_reasoning_effort="high"'),
        ("antigravity", "gemini-4-neon", "--effort=high"),
    ],
)
def test_preferred_model_effort_is_scoped_and_precedes_prompt(
    tmp_path: Path, agent_id: str, model: str, option: str
) -> None:
    from caseback.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(f'[providers.{agent_id}]\nmodel="{model}"\neffort="high"')
    cfg = load_config(path)
    assert not cfg.warnings
    agents = [a for a in agents_all() if a.id == agent_id]
    for prompt in ("", "review it"):
        decision = route(
            agents, Snapshot(NOW), cwd="/w", role="review", config=cfg, prompt=prompt, which=on_path
        )
        pick = decision.selected
        assert pick is not None
        assert pick.command[1:3] == (option, f"--model={model}")
        assert pick.read_only
        assert "high effort" in pick.label
        assert pick.to_dict()["effort"] == "high"
        if prompt:
            assert pick.command[-1].endswith(prompt)
    manual = route(
        agents,
        Snapshot(NOW),
        cwd="/w",
        config=cfg,
        prefer_agent=agent_id,
        prefer_model="another-model",
        which=on_path,
    )
    assert manual.selected is not None
    assert option not in manual.selected.command
    assert manual.selected.effort == ""
