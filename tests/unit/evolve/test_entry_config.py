"""四期：三入口共用的配置解析与预算口径。"""
from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.agent_core.agent_settings import (
    AgentSettings,
    BudgetSettings,
    LLMSettings,
    PlanningSettings,
)
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import TriggerLevel
from openkb_eval.evolve.entry_config import (
    DEFAULT_TRIGGER_LEVEL,
    build_budget,
    resolve_call_limit,
    resolve_trigger_level,
)


# ---------------------------------------------------------------------------
# 触发级别解析
# ---------------------------------------------------------------------------

def test_default_trigger_level_is_t2() -> None:
    assert resolve_trigger_level(None) is TriggerLevel.T2
    assert DEFAULT_TRIGGER_LEVEL is TriggerLevel.T2


def test_trigger_level_is_case_insensitive() -> None:
    assert resolve_trigger_level("t0") is TriggerLevel.T0
    assert resolve_trigger_level(" T3 ") is TriggerLevel.T3


def test_invalid_trigger_level_raises_config_error() -> None:
    with pytest.raises(ConfigError) as exc:
        resolve_trigger_level("T9")
    assert exc.value.error_code == "CONFIG_INVALID"


# ---------------------------------------------------------------------------
# 调用上限三态
# ---------------------------------------------------------------------------

def test_explicit_limit_wins_over_config() -> None:
    settings = AgentSettings(llm=LLMSettings(call_limit=10))
    assert resolve_call_limit(settings, TriggerLevel.T2, 3) == 3


def test_config_limit_used_when_no_explicit() -> None:
    settings = AgentSettings(llm=LLMSettings(call_limit=10))
    assert resolve_call_limit(settings, TriggerLevel.T2, None) == 10


def test_zero_config_means_unlimited() -> None:
    settings = AgentSettings(llm=LLMSettings(call_limit=0))
    assert resolve_call_limit(settings, TriggerLevel.T2, None) == 0


def test_level_default_used_when_config_unset() -> None:
    settings = AgentSettings()
    assert resolve_call_limit(settings, TriggerLevel.T2, None) == 40


def test_t0_always_zero_regardless_of_source() -> None:
    settings = AgentSettings(llm=LLMSettings(call_limit=99))
    assert resolve_call_limit(settings, TriggerLevel.T0, 50) == 0


def test_negative_explicit_limit_rejected() -> None:
    with pytest.raises(ConfigError) as exc:
        resolve_call_limit(AgentSettings(), TriggerLevel.T2, -1)
    assert exc.value.error_code == "CONFIG_INVALID"


# ---------------------------------------------------------------------------
# 预算账本
# ---------------------------------------------------------------------------

def test_budget_carries_config_values() -> None:
    settings = AgentSettings(
        budget=BudgetSettings(token_budget=1000, warn_ratio=0.8, plan_validation_limit=3)
    )
    ledger = build_budget(settings, TriggerLevel.T2, explicit_call_limit=5)
    assert ledger.llm_call_limit == 5
    assert ledger.token_budget == 1000
    assert ledger.warn_ratio == 0.8
    assert ledger.plan_validation_limit == 3
    assert ledger.zero_llm is False


def test_t0_budget_enables_zero_llm_gate() -> None:
    ledger = build_budget(AgentSettings(), TriggerLevel.T0)
    assert ledger.llm_call_limit == 0
    assert ledger.zero_llm is True


def test_budget_reads_file_config(tmp_path: Path) -> None:
    """同一份 YAML 经共享解析后应得到一致的预算，不再由各入口各自解释。"""
    from openkb_eval.evolve.entry_config import load_settings

    path = tmp_path / "agent.yaml"
    path.write_text(
        """
budget:
  token_budget: 2000
  warn_ratio: 0.75
  plan_validation_limit: 1
llm:
  call_limit: 7
""",
        encoding="utf-8",
    )
    settings = load_settings(str(path))
    ledger = build_budget(settings, TriggerLevel.T1)
    assert (ledger.llm_call_limit, ledger.token_budget, ledger.warn_ratio,
            ledger.plan_validation_limit) == (7, 2000, 0.75, 1)


# ---------------------------------------------------------------------------
# 三入口共用同一份配置（防回归）
# ---------------------------------------------------------------------------

def test_all_entries_share_loader() -> None:
    """三入口读取配置都必须走 entry_config，不能再各写一套。"""
    import inspect

    from openkb_eval.evolve import demo, demo_attribution_real, demo_real

    for module in (demo, demo_real, demo_attribution_real):
        source = inspect.getsource(module)
        # 真实入口必须使用共享的 build_llm_config / resolve_trigger_level
        if module is demo:
            assert "resolve_trigger_level" in source
        else:
            assert "build_llm_config" in source
            assert "resolve_trigger_level" in source
            # 不应再各自拼 override 字典
            assert "load_evalagent_llm_config(" not in source


def test_real_entries_accept_trigger_level() -> None:
    """两个真实入口的 argparse 都要有 --trigger-level。"""
    import inspect

    from openkb_eval.evolve import demo_attribution_real, demo_real

    for module in (demo_real, demo_attribution_real):
        assert '"--trigger-level"' in inspect.getsource(module)


def test_planning_forbidden_prefixes_still_default() -> None:
    """共享重构不得改变规划默认禁止前缀。"""
    assert PlanningSettings().forbidden_tool_prefixes == (
        "metric.write", "dataset.write", "report.override",
    )


def test_real_entries_reject_t0_upfront() -> None:
    """真实单阶段入口在 T0 下应在发请求前拒绝，而不是记成预算耗尽。"""
    from openkb_eval.evolve.entry_config import require_diagnostic_level

    with pytest.raises(ConfigError) as exc:
        require_diagnostic_level(TriggerLevel.T0, entry="demo-real")
    assert exc.value.error_code == "LEVEL_NOT_SUPPORTED"


def test_real_entries_allow_t1_t2_t3() -> None:
    from openkb_eval.evolve.entry_config import require_diagnostic_level

    for level in (TriggerLevel.T1, TriggerLevel.T2, TriggerLevel.T3):
        require_diagnostic_level(level, entry="demo-real")


# ---------------------------------------------------------------------------
# 密钥变量名：llm.api_key_env 必须真正生效
# ---------------------------------------------------------------------------

def test_build_llm_config_reads_custom_api_key_env() -> None:
    from openkb_eval.evolve.entry_config import build_llm_config

    settings = AgentSettings(
        llm=LLMSettings(
            base_url="http://x", model="m", api_key_env="MY_CUSTOM_KEY"
        )
    )
    config = build_llm_config(settings, env={"MY_CUSTOM_KEY": "secret-value"})
    assert config.is_complete
    assert config.api_key == "secret-value"


def test_build_llm_config_default_api_key_env() -> None:
    from openkb_eval.evolve.entry_config import build_llm_config

    settings = AgentSettings(llm=LLMSettings(base_url="http://x", model="m"))
    config = build_llm_config(
        settings, env={"OPENKB_EVALAGENT_LLM_API_KEY": "k1"}
    )
    assert config.api_key == "k1"


def test_build_llm_config_missing_custom_key_mentions_env_name() -> None:
    """缺 Key 时报错要指明实际查的是哪个变量，且不得回显 Key 值。"""
    from openkb_eval.evolve.entry_config import build_llm_config

    settings = AgentSettings(
        llm=LLMSettings(
            base_url="http://x", model="m", api_key_env="MY_CUSTOM_KEY"
        )
    )
    with pytest.raises(ConfigError) as exc:
        build_llm_config(settings, env={})
    message = str(exc.value)
    assert "MY_CUSTOM_KEY" in message
    assert "secret" not in message


def test_build_llm_config_does_not_fall_back_to_wrong_var() -> None:
    """自定义变量名有值、标准变量名无值时，不能反而报缺失。"""
    from openkb_eval.evolve.entry_config import build_llm_config

    settings = AgentSettings(
        llm=LLMSettings(base_url="http://x", model="m", api_key_env="ALT_KEY")
    )
    config = build_llm_config(settings, env={"ALT_KEY": "v"})
    assert config.is_complete


# ---------------------------------------------------------------------------
# 三入口统一入口函数
# ---------------------------------------------------------------------------

def test_all_entries_use_shared_loader() -> None:
    import inspect

    from openkb_eval.evolve import demo, demo_attribution_real, demo_real

    for module in (demo, demo_real, demo_attribution_real):
        source = inspect.getsource(module)
        assert "load_settings" in source
        assert "load_agent_settings(" not in source
