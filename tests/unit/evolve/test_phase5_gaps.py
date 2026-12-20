"""五期：补齐批次 1–8 落地项的测试覆盖（缺口归零）。

覆盖范围（对应 DEV-026～DEV-036）：
- T0 注册表缺失：``demo --trigger-level T0`` 明确报 ``T0_REGISTRY_MISSING``；
- 校验器负数上限：``max_sample_size`` / ``max_probe_calls`` / ``max_probe_steps``；
- token 软预算端到端：越过软预算只在运行日志留一条 ``TOKEN_BUDGET_WARNING``，不停止运行；
- 三入口负值参数：统一 ``CONFIG_INVALID`` → 退出码 2；
- 运行日志备注白名单：未登记文案被丢弃并留下 ``message_omitted``。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import TriggerLevel
from openkb_eval.evolve.context import BudgetLedger, RunContext
from openkb_eval.evolve.demo import main as demo_main
from openkb_eval.evolve.runlog import _log_notes, _safe_note_message


# ---------------------------------------------------------------------------
# T0 注册表缺失
# ---------------------------------------------------------------------------

def test_demo_t0_without_registry_reports_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """T0 必须按注册表求解清单；没配 registry_path 时要明确报错，而不是跳过校验照跑。"""
    config = tmp_path / "agent.yaml"
    config.write_text("perception:\n  registry_path: \"\"\n", encoding="utf-8")
    code = demo_main(["--config", str(config), "--trigger-level", "T0", "--run-id", "RUN-T0-NOREG"])
    assert code == 2
    captured = capsys.readouterr()
    assert "T0_REGISTRY_MISSING" in captured.err or "registry_path" in captured.err


def test_demo_t0_with_registry_runs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """配了合法注册表时 T0 允许启动，且不发起任何评测侧 LLM 调用。"""
    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps(
            {
                "version": "v1",
                "metrics": [
                    {
                        "metric_id": "recall_cross_domain",
                        "trigger_levels": ["T0", "T1", "T2", "T3"],
                        "backend_type": "deterministic",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    config = tmp_path / "agent.yaml"
    config.write_text(
        f"perception:\n  registry_path: {registry}\n", encoding="utf-8"
    )
    code = demo_main(
        ["--config", str(config), "--trigger-level", "T0", "--run-id", "RUN-T0-OK"]
    )
    out = capsys.readouterr().out
    # 收紧断言：T0 必为 NOT_SUPPORTED（README 口径 = 2），且实际零 LLM 调用。
    assert code == 2
    assert "[T0]" in out
    assert "terminal_state=NOT_SUPPORTED" in out
    assert "模拟 LLM 调用=0" in out
    assert "T0 触发级别不启动完整诊断闭环" in out


# ---------------------------------------------------------------------------
# 校验器负数上限（DEV-034 新增校验）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("kwargs", "expect_error"),
    [
        ({"max_sample_size": -1}, True),
        ({"max_probe_calls": -1}, True),
        ({"max_probe_steps": -1}, True),
        ({"max_probe_steps": 0}, False),
        ({"max_sample_size": 0}, False),
    ],
)
def test_plan_validator_rejects_negative_limits(kwargs: dict, expect_error: bool) -> None:
    from openkb_eval.agent_core.registry import ToolRegistry
    from openkb_eval.evolve.validator import PlanValidator

    if expect_error:
        with pytest.raises(ConfigError) as exc:
            PlanValidator(ToolRegistry(), **kwargs)
        assert exc.value.error_code == "CONFIG_INVALID"
    else:
        PlanValidator(ToolRegistry(), **kwargs)  # 0 是有效值，不抛


# ---------------------------------------------------------------------------
# token 软预算端到端
# ---------------------------------------------------------------------------

def test_token_soft_budget_warns_but_does_not_stop() -> None:
    """token 只作成本预警：越过软预算要落一条告警，但运行照常完成、不被停止。"""
    from openkb_eval.agent_core.models import AgentRunTerminalState, Executor, StageName
    from openkb_eval.evolve.loop import EvalAgentRunner
    from openkb_eval.evolve.stages.base import StageOutcome

    class _TokenBurningStage:
        """模拟一次真实调用回填 token；不改动流程，只用来验证软预警出口。"""

        name = StageName.PLANNING
        executor = Executor.DETERMINISTIC

        def run(self, ctx: RunContext) -> StageOutcome:
            ctx.budget.record_tokens(tokens_in=500, tokens_out=500)
            return StageOutcome(stage=self.name, status="OK")

    runner = EvalAgentRunner(
        [_TokenBurningStage()],
        llm_call_limit=5,
        token_budget=100,
        warn_ratio=0.9,
    )
    result = runner.run(run_id="RUN-TOKEN-WARN", target_id="T")
    # 软预算不是硬停：运行正常完成
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
    warnings = [n for n in result.log.notes if n.error_code == "TOKEN_BUDGET_WARNING"]
    assert len(warnings) == 1
    assert warnings[0].message == "token 成本已达软预算"
    assert result.log.total_cost.tokens_in == 500
    assert result.log.total_cost.tokens_out == 500


# ---------------------------------------------------------------------------
# 三入口负值参数
# ---------------------------------------------------------------------------

def test_demo_negative_limit_is_flow_failure() -> None:
    assert demo_main(["--llm-call-limit", "-1", "--run-id", "RUN-NEG"]) == 2


def _run_entry(module, argv: list[str]) -> int:
    """在无 Key 环境下跑真实入口：负数参数必须在「缺 Key」之前报出来。"""
    return module.main(argv)


def test_real_entries_negative_limit_before_missing_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """两个真实入口对非法参数应先报参数错误，不能被「缺 Key」掩盖。"""
    from openkb_eval.evolve import demo_attribution_real, demo_real

    monkeypatch.delenv("OPENKB_EVALAGENT_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENKB_EVALAGENT_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENKB_EVALAGENT_LLM_MODEL", raising=False)

    for module in (demo_real, demo_attribution_real):
        code = _run_entry(module, ["--llm-call-limit", "-1"])
        err = capsys.readouterr().err
        assert code == 2
        assert "不得为负" in err
        assert "配置缺失" not in err


# ---------------------------------------------------------------------------
# 运行日志备注白名单
# ---------------------------------------------------------------------------

def test_unlisted_note_message_is_omitted_not_dropped() -> None:
    """不在白名单的文案不能落库，但必须留 ``message_omitted=True`` 说明「本来有说明」。"""
    from openkb_eval.evolve.context import utcnow

    ctx = RunContext(
        run_id="RUN-NOTE",
        target_id="T",
        trigger_level=TriggerLevel.T2,
        trigger_source="test",
        trigger_time=utcnow(),
        budget=BudgetLedger(llm_call_limit=1),
    )
    ctx.add_note(
        "planning",
        "这条说明里可能含敏感内容：api_key=sk-should-not-leak",
        error_code="SOME_CODE",
    )
    notes = _log_notes(ctx)
    assert len(notes) == 1
    assert notes[0].message is None
    assert notes[0].message_omitted is True
    assert "sk-should-not-leak" not in (notes[0].model_dump_json())


def test_whitelisted_note_message_is_kept() -> None:
    message, omitted = _safe_note_message("T0 触发级别不启动完整诊断闭环")
    assert message == "T0 触发级别不启动完整诊断闭环"
    assert omitted is False


# ---------------------------------------------------------------------------
# 合并 agent_merge 后的回归：handoff 路径与配置化 rules_path（None）共存
# ---------------------------------------------------------------------------

def test_handoff_path_works_without_explicit_rules(tmp_path: Path) -> None:
    """rules_path 默认 None（读配置）时，v1.2 handoff 路径不得 Path(None) 崩溃。"""
    from openkb_eval.evolve.demo import run_demo

    result = run_demo(
        run_id="RUN-HANDOFF-NONE",
        handoff_db=tmp_path / "h.db",
        mock=True,
    )
    assert result.log.terminal_state.value == "COMPLETED"
    assert result.log.total_cost.llm_calls >= 1
