"""三期接线：配置真正作用到感知、规划与行动阶段。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.agent_core.agent_settings import (
    ActionSettings,
    AgentSettings,
    PerceptionSettings,
    PlanningSettings,
)
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.demo import run_demo


def _run(tmp_path: Path, settings: AgentSettings, **kwargs):
    return run_demo(
        run_id=kwargs.pop("run_id", "RUN-P3-1"),
        settings=settings,
        mock=True,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 感知：default_window 回落
# ---------------------------------------------------------------------------

def _rules_without_window(tmp_path: Path) -> Path:
    path = tmp_path / "rules.yaml"
    path.write_text(
        """
rules_version: "test-1"
is_example: true
rules:
  - rule_id: "R1"
    rule_version: "1"
    applies_to:
      metric_ids: ["recall_cross_domain"]
    threshold:
      type: "down_by_pp"
      value: 5.0
    preconditions:
      min_sample_size: 100
      same_dataset_version: true
    action: "create_incident"
    enabled: true
""",
        encoding="utf-8",
    )
    return path


def test_rules_window_falls_back_to_config(tmp_path: Path) -> None:
    """规则未写 window 时用 perception.default_window，而不是直接报错。"""
    rules = _rules_without_window(tmp_path)
    settings = AgentSettings(perception=PerceptionSettings(default_window=3))
    # 通过 build_runner 直接验证规则加载，避免依赖场景数据是否命中。
    from openkb_eval.evolve.rules import FileRuleRepository

    ruleset = FileRuleRepository(rules, default_window=settings.perception.default_window).load_active()
    assert ruleset.rules[0].window_periods == 3


def test_rules_window_missing_without_default_is_error(tmp_path: Path) -> None:
    rules = _rules_without_window(tmp_path)
    from openkb_eval.evolve.rules import FileRuleRepository

    with pytest.raises(ConfigError) as exc:
        FileRuleRepository(rules).load_active()
    assert exc.value.error_code == "RULE_CONFIG_INVALID"


# ---------------------------------------------------------------------------
# 规划：forbidden_tool_prefixes / max_probe_steps
# ---------------------------------------------------------------------------

def test_forbidden_prefixes_reach_validator() -> None:
    """配置里的禁止前缀必须进入 PlanValidator，不能只用模块常量。"""
    from openkb_eval.agent_core.registry import ToolRegistry
    from openkb_eval.evolve.validator import PlanValidator

    validator = PlanValidator(
        ToolRegistry(), forbidden_tool_prefixes=("probe.inject", "custom.block")
    )
    assert validator.forbidden_tool_prefixes == ("probe.inject", "custom.block")


def test_max_probe_steps_reaches_validator() -> None:
    from openkb_eval.agent_core.registry import ToolRegistry
    from openkb_eval.evolve.validator import PlanValidator

    validator = PlanValidator(ToolRegistry(), max_probe_steps=2)
    assert validator.max_probe_calls == 2


def test_planning_stage_carries_forbidden_prefixes() -> None:
    from openkb_eval.agent_core.registry import ToolRegistry
    from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage

    class _Client:
        def complete(self, *a, **k):  # pragma: no cover - 不实际调用
            raise AssertionError("不应调用")

    stage = PlanningStage(
        _Client(),
        ToolRegistry(),
        PlanningInput(available_tools=(), capability_summary={}),
        forbidden_tool_prefixes=("custom.block",),
        max_probe_steps=4,
    )
    assert stage.forbidden_tool_prefixes == ("custom.block",)
    assert stage.max_probe_steps == 4


# ---------------------------------------------------------------------------
# 行动：重试策略与 inject 授权
# ---------------------------------------------------------------------------

def test_action_policy_from_settings() -> None:
    from openkb_eval.evolve.demo import _action_policy

    settings = AgentSettings(
        action=ActionSettings(max_attempts=3, retry_delay_ms=100, max_retry_delay_ms=500)
    )
    policy = _action_policy(settings)
    assert policy is not None
    assert (policy.max_attempts, policy.retry_delay_ms, policy.max_retry_delay_ms) == (3, 100, 500)


def test_action_policy_none_without_settings() -> None:
    from openkb_eval.evolve.demo import _action_policy

    assert _action_policy(None) is None


def test_inject_authorization_defaults_off() -> None:
    from openkb_eval.evolve.demo import _authorized_tools

    assert _authorized_tools(AgentSettings()) == frozenset()


def test_inject_authorization_enabled_only_when_configured() -> None:
    from openkb_eval.evolve.demo import _authorized_tools

    settings = AgentSettings(action=ActionSettings(inject_enabled=True))
    # inject 与 rollback 必须成对授权（只放行 inject 会导致无法清理的残留）。
    assert _authorized_tools(settings) == frozenset({"probe.inject", "probe.rollback"})


# ---------------------------------------------------------------------------
# 感知：changelog_mode
# ---------------------------------------------------------------------------

def test_changelog_off_drops_summary() -> None:
    from openkb_eval.evolve.changelog_policy import summary_for_attribution

    assert summary_for_attribution("off", "有变更") == ""


def test_changelog_context_only_keeps_summary() -> None:
    from openkb_eval.evolve.changelog_policy import summary_for_attribution

    assert summary_for_attribution("context_only", "有变更") == "有变更"


def test_changelog_alerting_is_rejected() -> None:
    from openkb_eval.evolve.changelog_policy import assert_supported

    with pytest.raises(ConfigError) as exc:
        assert_supported("alerting")
    assert exc.value.error_code == "CHANGELOG_MODE_UNSUPPORTED"


def test_changelog_summary_matches_mode_in_demo() -> None:
    from openkb_eval.evolve.changelog_policy import CHANGELOG_READ_FAILED_SUMMARY
    from openkb_eval.evolve.demo import MOCK_CHANGELOG_SUMMARY, changelog_summary_for_attribution

    off = AgentSettings(perception=PerceptionSettings(changelog_mode="off"))
    ctx_only = AgentSettings(perception=PerceptionSettings(changelog_mode="context_only"))
    with_changelog = {"audit": {"changelog": [{"changed_at": "W41", "summary": "版本升级"}]}}

    assert changelog_summary_for_attribution(off, with_changelog) == ""
    assert "版本升级" in changelog_summary_for_attribution(ctx_only, with_changelog)
    # 场景里没有变更日志 → 读失败标记，而不是伪装成「无变更」
    assert changelog_summary_for_attribution(ctx_only, {}) == CHANGELOG_READ_FAILED_SUMMARY
    # 读到了、确实没有变更 → 空背景（与读失败可区分）
    assert changelog_summary_for_attribution(ctx_only, {"audit": {"changelog": []}}) == ""
    # 未给配置时保持旧行为
    assert changelog_summary_for_attribution(None) == MOCK_CHANGELOG_SUMMARY


# ---------------------------------------------------------------------------
# 回归：默认配置仍能跑通闭环
# ---------------------------------------------------------------------------

def test_default_settings_still_runs_full_loop(tmp_path: Path) -> None:
    from openkb_eval.agent_core.agent_settings import Approver, EvolutionSettings

    settings = AgentSettings(
        evolution=EvolutionSettings(
            approvers=(Approver("a", "quality"), Approver("b", "ops"))
        )
    )
    result = _run(tmp_path, settings)
    assert result.log.terminal_state.value == "COMPLETED"


# ---------------------------------------------------------------------------
# 真实验证入口与自检：同一份配置约束所有入口
# ---------------------------------------------------------------------------

def test_demo_real_carries_planning_config(monkeypatch) -> None:
    """demo_real 的规划阶段必须用配置里的禁止前缀与探针上限。"""
    from openkb_eval.evolve import demo_real

    captured: dict[str, object] = {}

    class _Client:
        def complete(self, *a, **k):  # pragma: no cover - 不实际调用
            raise AssertionError("不应调用")

    def _fake_stage(client, registry, data, **kwargs):
        captured.update(kwargs)
        raise AssertionError("到此为止")

    monkeypatch.setattr(demo_real, "OpenAICompatClient", lambda _cfg: _Client())
    monkeypatch.setattr(demo_real, "PlanningStage", _fake_stage)
    from openkb_eval.agent_core.config import EvalAgentLLMConfig

    # 连接参数现由共享的 entry_config.build_llm_config 统一解析，故在此打桩。
    monkeypatch.setattr(
        demo_real,
        "build_llm_config",
        lambda _settings: EvalAgentLLMConfig(
            base_url="http://fake", api_key="k", model="m"
        ),
    )
    monkeypatch.setattr(demo_real, "load_env_file", lambda *_: None)
    monkeypatch.setattr(demo_real, "find_project_root", lambda: Path("."))

    settings = AgentSettings(
        planning=PlanningSettings(
            max_probe_steps=3, forbidden_tool_prefixes=("custom.block",)
        )
    )
    with pytest.raises(AssertionError):
        demo_real.run_real_planning(10, settings=settings)
    assert captured["forbidden_tool_prefixes"] == ("custom.block",)
    assert captured["max_probe_steps"] == 3


def test_default_window_must_be_positive(tmp_path: Path) -> None:
    from openkb_eval.agent_core.agent_settings import load_agent_settings

    path = tmp_path / "agent.yaml"
    path.write_text("perception:\n  default_window: 0\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_agent_settings(path)
    assert exc.value.error_code == "CONFIG_INVALID"


def test_check_config_rejects_alerting_changelog(tmp_path: Path) -> None:
    from openkb_eval.agent_cli.commands.check_config import main

    path = tmp_path / "agent.yaml"
    path.write_text("perception:\n  changelog_mode: alerting\n", encoding="utf-8")
    assert main(str(path)) == 2


def test_forbidden_prefixes_can_be_extended(tmp_path: Path) -> None:
    """配置可在硬约束之外追加前缀。"""
    from openkb_eval.agent_core.agent_settings import load_agent_settings

    path = tmp_path / "agent.yaml"
    path.write_text(
        "planning:\n  forbidden_tool_prefixes: "
        "[metric.write, dataset.write, report.override, custom.block]\n",
        encoding="utf-8",
    )
    settings = load_agent_settings(path)
    assert "custom.block" in settings.planning.forbidden_tool_prefixes


def test_forbidden_prefixes_cannot_drop_mandatory(tmp_path: Path) -> None:
    """删除需求硬约束项必须拒绝，而不是静默用默认值补齐。"""
    from openkb_eval.agent_core.agent_settings import load_agent_settings

    path = tmp_path / "agent.yaml"
    path.write_text(
        "planning:\n  forbidden_tool_prefixes: [metric.write, dataset.write]\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc:
        load_agent_settings(path)
    assert exc.value.error_code == "CONFIG_INVALID"


def test_forbidden_prefixes_empty_list_is_rejected(tmp_path: Path) -> None:
    from openkb_eval.agent_core.agent_settings import load_agent_settings

    path = tmp_path / "agent.yaml"
    path.write_text("planning:\n  forbidden_tool_prefixes: []\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_agent_settings(path)


def test_escalation_rules_rejected_until_wired(tmp_path: Path) -> None:
    """升级规则链路未接入：配了内容要报错，而不是默默不判。"""
    from openkb_eval.agent_core.agent_settings import load_agent_settings

    path = tmp_path / "agent.yaml"
    path.write_text(
        "perception:\n  escalation_rules:\n    - {from_level: T0, to_level: T2}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc:
        load_agent_settings(path)
    assert exc.value.error_code == "ESCALATION_RULES_UNSUPPORTED"


def test_escalation_rules_empty_is_allowed(tmp_path: Path) -> None:
    from openkb_eval.agent_core.agent_settings import load_agent_settings

    path = tmp_path / "agent.yaml"
    path.write_text("perception:\n  escalation_rules: []\n", encoding="utf-8")
    assert load_agent_settings(path).perception.escalation_rules == ()
