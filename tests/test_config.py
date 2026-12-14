from __future__ import annotations

from pathlib import Path

import pytest

from caseback.config import BUILTIN_ROLES, RoleCandidate, RoutingConfig, config_path, load_config


def test_missing_or_invalid_config_falls_back_to_defaults(tmp_path: Path) -> None:
    assert load_config(tmp_path / "missing.toml") == RoutingConfig()
    broken = tmp_path / "broken.toml"
    broken.write_text("not = [valid toml", encoding="utf-8")
    loaded = load_config(broken)
    assert loaded.roles == RoutingConfig().roles
    [warning] = loaded.warnings
    assert warning.startswith("isn't valid TOML")


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("providers = 1", "providers should be tables"),
        ("[providers.NOT_VALID]", "valid agent id"),
        ("[providers.codex]\ntier='Plus'", "unknown key 'tier'"),
        ("[providers.codex]\nplan=20", "plan should be a short label"),
        ("[providers.codex]\nmodel='--help'", "model should be a model id"),
        ("[providers.codex]\neffort='high'", "effort requires a preferred model"),
        ("[providers.codex]\neffort='high --other'", "effort should be"),
        ("[providers.codex]\neffort=[]", "effort should be"),
        ("[providers.codex]\ncapacity=true", "capacity should be a number"),
        ("[providers.codex]\ncapacity=nan", "capacity should be a number"),
        ("[providers.codex]\ncapacity=-2", "capacity should be a number"),
        ("high_usage_percent = 70", "unknown table or key 'high_usage_percent'"),
        ("[role.code]\ncandidates = ['codex']", "unknown table or key 'role'"),
        ("[routing]\nhigh_usage_precent = 70", "[routing]: unknown key 'high_usage_precent'"),
        ('[routing]\nhigh_usage_percent = "lots"', "high_usage_percent should be a number"),
        ('[routing]\ndefault_order = "codex"', "default_order should be a list"),
        ("[routing]\ndefault_order = ['codex', 'no way']", "'no way' isn't an agent id"),
        ("[roles.Security]\ncandidates = ['codex']", "[roles.Security]: a role's name"),
        ("[roles.code]\ncandidates = ['claude', 3]", "candidates: 3 isn't"),
        ("[roles.code]\ncandidates = [{agent='claude', model='opus 4!'}]", "no usable candidates"),
        ("[roles.code]\nread_only = 'yes'", "read_only should be true or false"),
        ("[roles.mine]\nread_only = true", "[roles.mine] needs candidates"),
    ],
)
def test_what_config_ignores_it_says(tmp_path: Path, text: str, said: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    loaded = load_config(path)
    assert any(said in w for w in loaded.warnings), loaded.warnings


def test_a_good_config_has_no_warnings(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[routing]\nhigh_usage_percent = 70\n[roles.mine]\ncandidates = ["codex"]\n',
        encoding="utf-8",
    )
    assert load_config(path).warnings == ()


def test_config_path_honours_xdg_config_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert config_path() == tmp_path / "caseback" / "config.toml"


def test_valid_toml_overrides_thresholds_and_merges_roles(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[routing]
high_usage_percent = 70
show_warm_session = false
default_order = ["codex", "claude", "antigravity"]

[roles.review]
read_only = true
candidates = [
  { agent = "antigravity" },
  { agent = "claude", model = "opus" },
]

[roles.security]
read_only = true
candidates = ["codex", { agent = "claude", model = "sonnet" }]
""",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.high_usage_percent == 70.0
    assert cfg.show_warm_session is False
    assert cfg.default_order == ("codex", "claude", "antigravity")
    assert cfg.roles["review"].candidates == (
        RoleCandidate("antigravity"),
        RoleCandidate("claude", "opus"),
    )
    assert cfg.roles["security"].read_only is True
    assert cfg.roles["security"].candidates == (
        RoleCandidate("codex"),
        RoleCandidate("claude", "sonnet"),
    )
    # other built-in roles stay intact
    assert cfg.roles["code"] == BUILTIN_ROLES["code"]
    assert cfg.role_names()[: len(BUILTIN_ROLES)] == tuple(BUILTIN_ROLES)
    assert cfg.role_names()[-1] == "security"


def test_invalid_entries_in_config_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[routing]
high_usage_percent = 250
show_warm_session = "yes"
default_order = ["../bad", "codex", "codex"]

[roles."BAD NAME"]
candidates = ["claude"]

[roles.custom]
candidates = [
  { agent = "claude", model = "bad model; rm -rf /" },
  { agent = "codex", model = "gpt-5.3-codex" },
]
""",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.high_usage_percent == 80.0
    assert cfg.show_warm_session is True
    assert cfg.default_order == ("codex",)
    assert "BAD NAME" not in cfg.roles
    assert cfg.roles["custom"].candidates == (RoleCandidate("codex", "gpt-5.3-codex"),)
