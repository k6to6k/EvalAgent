"""agent_settings 加载与三态解析的单元测试。"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from openkb_eval.agent_core.agent_settings import (
    DEFAULT_CALL_LIMIT,
    DEFAULT_CALL_LIMIT_BY_LEVEL,
    AgentSettings,
    LLMSettings,
    load_agent_settings,
    validate_approvers,
)
from openkb_eval.agent_core.errors import ConfigError


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "agent.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_file_falls_back_to_defaults(tmp_path: Path) -> None:
    settings = load_agent_settings(tmp_path / "not-exists.yaml")
    assert settings.llm.call_limit is None
    assert settings.llm.timeout_s == 60.0
    assert settings.perception.changelog_mode == "context_only"
    assert settings.perception.default_window == 2
    assert settings.evolution.on_gain_missed == "mark_ineffective"
    assert settings.evolution.auto_rollback is False


def test_invalid_yaml_raises(tmp_path: Path) -> None:
    path = _write(tmp_path, "llm: [unclosed")
    with pytest.raises(ConfigError):
        load_agent_settings(path)


def test_invalid_number_raises(tmp_path: Path) -> None:
    path = _write(tmp_path, "llm:\n  timeout_s: 'abc'\n")
    with pytest.raises(ConfigError):
        load_agent_settings(path)


def test_negative_call_limit_raises(tmp_path: Path) -> None:
    path = _write(tmp_path, "llm:\n  call_limit: -1\n")
    with pytest.raises(ConfigError):
        load_agent_settings(path)


def test_inline_secret_in_api_key_env_rejected(tmp_path: Path) -> None:
    """api_key_env 只接受变量名；把 sk-xxx 贴进去必须直接拒绝。"""
    path = _write(tmp_path, "llm:\n  api_key_env: sk-abcdef123456\n")
    with pytest.raises(ConfigError):
        load_agent_settings(path)


def test_non_bool_switch_rejected(tmp_path: Path) -> None:
    """YAML 里的 "false" 是字符串，bool() 会得到 True，会把安全开关静默反转。"""
    path = _write(tmp_path, "action:\n  inject_enabled: 'false'\n")
    with pytest.raises(ConfigError):
        load_agent_settings(path)


def test_unknown_root_cause_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "attribution:\n  root_cause_classes: [DATA, MAGIC]\n")
    with pytest.raises(ConfigError):
        load_agent_settings(path)


def test_non_mapping_escalation_rule_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "perception:\n  escalation_rules: [oops]\n")
    with pytest.raises(ConfigError):
        load_agent_settings(path)


def test_invalid_changelog_mode_raises(tmp_path: Path) -> None:
    path = _write(tmp_path, "perception:\n  changelog_mode: sometimes\n")
    with pytest.raises(ConfigError):
        load_agent_settings(path)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("null", None),
        ("0", 0),
        ("7", 7),
    ],
)
def test_call_limit_parsing(tmp_path: Path, raw: str, expected: int | None) -> None:
    path = _write(tmp_path, f"llm:\n  call_limit: {raw}\n")
    assert load_agent_settings(path).llm.call_limit == expected


def test_resolve_call_limit_priority() -> None:
    configured = replace(AgentSettings(), llm=replace(LLMSettings(), call_limit=13))

    # 显式传参压过配置
    assert configured.resolve_call_limit("T2", explicit=5) == 5
    # 无显式时用配置
    assert configured.resolve_call_limit("T2") == 13
    # 未配置时按级别默认
    empty = AgentSettings()
    for level, expected in DEFAULT_CALL_LIMIT_BY_LEVEL.items():
        assert empty.resolve_call_limit(level) == expected
    # 未定义的级别不能退化成「不限」，同样受默认上限约束
    assert empty.resolve_call_limit("UNKNOWN") == DEFAULT_CALL_LIMIT
    assert DEFAULT_CALL_LIMIT > 0
    # T0 是零评测侧 LLM 级别，解析结果为 0，由调用方转成「禁止调用」而非「不限」
    assert empty.resolve_call_limit("T0") == 0


def test_t0_ignores_every_source_of_limit() -> None:
    """T0 不允许评测侧 LLM：显式传参或配置值都不能把它变成「允许调用」。"""
    settings = replace(AgentSettings(), llm=replace(LLMSettings(), call_limit=40))
    assert settings.resolve_call_limit("T0", explicit=10) == 0
    assert settings.resolve_call_limit("T0") == 0


def test_explicit_zero_means_unlimited() -> None:
    settings = replace(AgentSettings(), llm=replace(LLMSettings(), call_limit=40))
    # 显式 0 不被配置或级别默认覆盖
    assert settings.resolve_call_limit("T2", explicit=0) == 0


def test_env_layer_applies_when_file_omits_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_CALL_LIMIT", "7")
    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_WARN_RATIO", "0.5")
    # 文件未写 call_limit / warn_ratio：环境变量补位
    path = _write(tmp_path, "llm:\n  model: m1\nbudget:\n  token_budget: 3\n")
    settings = load_agent_settings(path)
    assert settings.llm.call_limit == 7
    assert settings.budget.warn_ratio == 0.5
    assert settings.budget.token_budget == 3


def test_file_wins_over_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_CALL_LIMIT", "7")
    path = _write(tmp_path, "llm:\n  call_limit: 13\n")
    assert load_agent_settings(path).llm.call_limit == 13


def test_env_applies_without_config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_TOKEN_BUDGET", "11")
    settings = load_agent_settings(tmp_path / "missing.yaml")
    assert settings.budget.token_budget == 11


def test_invalid_env_value_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_CALL_LIMIT", "-3")
    with pytest.raises(ConfigError):
        load_agent_settings(tmp_path / "missing.yaml")


def test_approvers_requires_two_distinct_roles() -> None:
    from openkb_eval.agent_core.agent_settings import Approver, EvolutionSettings

    one = AgentSettings(evolution=EvolutionSettings(approvers=(Approver("a", "q"),)))
    with pytest.raises(ConfigError):
        validate_approvers(one)

    same_role = AgentSettings(
        evolution=EvolutionSettings(approvers=(Approver("a", "q"), Approver("b", "q")))
    )
    with pytest.raises(ConfigError):
        validate_approvers(same_role)

    ok = AgentSettings(
        evolution=EvolutionSettings(approvers=(Approver("a", "q"), Approver("b", "ops")))
    )
    validate_approvers(ok)


def test_example_file_is_loadable() -> None:
    root = Path(__file__).resolve().parents[3]
    example = root / "config" / "agent.example.yaml"
    if not example.is_file():  # pragma: no cover - 打包环境无样例文件时跳过
        pytest.skip("样例配置不在当前检出中")
    settings = load_agent_settings(example)
    assert settings.llm.api_key_env == "OPENKB_EVALAGENT_LLM_API_KEY"
    assert settings.perception.t0_solve_enabled is True
    assert len(settings.evolution.approvers) == 2
    validate_approvers(settings)
