"""统一启动入口：跑一条固定的模拟案例。

用法::

    python -m openkb_eval.evolve.demo                       # 使用内置默认场景
    python -m openkb_eval.evolve.demo --scenario path.yaml  # 指定场景文件
    python -m openkb_eval.evolve.demo --json                # 输出运行记录 JSON

退出码（与 requirements 中「运行门禁」口径保持一致的简化版）::

    0  五阶段运行完成，或按规则正常结束（NO_INCIDENT / 证据不足）
    2  计划失败、执行失败、配置错误等流程性失败
    3  预算耗尽

⚠️ 本入口只会运行 **Mock 流程**：不调用真实模型、不访问 Probe / Metric / Dataset，
也不写入任何正式评测结果。运行输出带 ``[MOCK-RUN]`` 前缀与 ``mock_boundary`` 标记。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import yaml

from openkb_eval.core.errors import ConfigError
from openkb_eval.core.models import AgentRunTerminalState, TriggerLevel, TriggerType
from openkb_eval.evolve.llm.mock_client import (
    TASK_ATTRIBUTE_INCIDENT,
    TASK_PLAN_RECIPE,
    MockLLMClient,
)
from openkb_eval.evolve.loop import AgentRunResult, EvalAgentRunner
from openkb_eval.evolve.rules import FileRuleRepository, MetricSample
from openkb_eval.evolve.stages.action import ActionStage
from openkb_eval.evolve.stages.attribution import AttributionInput, AttributionStage
from openkb_eval.evolve.stages.base import Stage
from openkb_eval.evolve.stages.evolution import EvolutionStage
from openkb_eval.evolve.stages.perception import PerceptionInput, PerceptionStage
from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage
from openkb_eval.evolve.tools.mock_tools import build_mock_registry


def _project_root() -> Path:
    """定位工程根目录（含 ``pyproject.toml`` 的目录）。

    兼容两种运行方式：``pip install -e .`` 后的安装态、以及仓库内直接运行。
    找不到时退化为 ``src/openkb_eval`` 的上级，便于给出可读的路径错误。
    """
    for parent in Path(__file__).resolve().parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return Path(__file__).resolve().parents[3]


PROJECT_ROOT = _project_root()
DEFAULT_RULES = PROJECT_ROOT / "config" / "rules" / "example_rules.yaml"
DEFAULT_SCENARIO = PROJECT_ROOT / "fixtures" / "scenario_cross_domain_recall.yaml"

MOCK_PREFIX = "[MOCK-RUN]"

#: 命令行退出码（README 第 53 行口径）：
#: 0 = 正常收敛（含无事故 / 证据不足）/ 2 = 流程性失败或配置错误 / 3 = 预算耗尽。
EXIT_OK = 0
EXIT_FLOW_FAILURE = 2
EXIT_BUDGET_EXCEEDED = 3

_EXIT_CODES = {
    AgentRunTerminalState.COMPLETED: 0,
    AgentRunTerminalState.NO_INCIDENT: 0,
    AgentRunTerminalState.INSUFFICIENT_EVIDENCE: 0,
    AgentRunTerminalState.PLAN_FAILED: 2,
    AgentRunTerminalState.NOT_SUPPORTED: 2,
    AgentRunTerminalState.EXEC_FAILED: 2,
    AgentRunTerminalState.ABORTED: 2,
    AgentRunTerminalState.BUDGET_EXCEEDED: 3,
}


def _to_samples(entry: dict[str, Any]) -> MetricSample:
    """把场景中的 ``metric_samples[]`` 一项转换为 ``MetricSample``。

    场景结构（fixtures/scenario_*.yaml）::

        metric_samples:
          - metric_id: "M1-02"
            dataset_version: "QA-D2@v2.4.0"
            points: [{period, value, sample_size}, ...]
    """
    points: list[dict[str, Any]] = list(entry["points"])
    return MetricSample(
        metric_id=str(entry["metric_id"]),
        dataset_version=str(entry["dataset_version"]),
        periods=tuple(str(p["period"]) for p in points),
        values=tuple(float(p["value"]) for p in points),
        sample_sizes=tuple(int(p["sample_size"]) for p in points),
    )


def _render_mock_outputs(run_id: str, scenario: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """把场景中的占位符 ``{run_id}`` 替换为实际 run_id（保证阶段产物可关联到同一轮运行）。"""
    return {
        TASK_PLAN_RECIPE: json.loads(
            json.dumps(scenario["plan"], ensure_ascii=False).replace("{run_id}", run_id)
        ),
        TASK_ATTRIBUTE_INCIDENT: json.loads(
            json.dumps(scenario["attribution"], ensure_ascii=False).replace("{run_id}", run_id)
        ),
    }


def build_runner(
    scenario: dict[str, Any],
    *,
    rules_path: Path | str = DEFAULT_RULES,
    run_id: str,
    llm_call_limit: int = 0,
) -> tuple[EvalAgentRunner, dict[str, Any]]:
    """按场景组装五阶段（Mock）。返回 (runner, scenario)，供 Demo 与测试复用。"""
    ruleset = FileRuleRepository(rules_path).load_active()
    registry, _tools = build_mock_registry(scenario)

    perception_input = PerceptionInput(
        target_id=str(scenario.get("target_id", "SYS-MOCK-001")),
        metric_samples=tuple(_to_samples(points) for points in scenario["metric_samples"]),
        trigger_type=TriggerType.METRIC_DROP,
        is_mock=True,
    )
    client = MockLLMClient(_render_mock_outputs(run_id, scenario))

    stages: list[Stage] = [
        PerceptionStage(ruleset, perception_input),
        PlanningStage(
            client,
            registry,
            PlanningInput(
                available_tools=tuple(spec.name for spec in registry.list_specs()),
                capability_summary={
                    "probe.audit": "available (mock)",
                    "metric.run": "available (mock)",
                },
            ),
        ),
        ActionStage(registry),
        AttributionStage(
            client,
            AttributionInput(change_log_summary="Mock：见 audit changelog 分块"),
        ),
        EvolutionStage(),
    ]
    runner = EvalAgentRunner(
        stages,
        llm_call_limit=llm_call_limit,
        rules_version=f"{ruleset.rules_version}{'(example)' if ruleset.is_example else ''}",
    )
    return runner, scenario


def load_scenario(path: str | Path) -> dict[str, Any]:
    """读取场景 YAML；文件缺失 / 语法错误 / 根节点非对象统一抛 ``ConfigError``。

    为什么在入口处转换：``--scenario`` 是用户输入，未捕获时进程以 traceback 退出（退出码 1），
    与 README「配置错误 → 2」不符，也让 CI 无法区分「配置写错」和「程序 bug」。
    """
    scenario_path = Path(path)
    if not scenario_path.is_file():
        raise ConfigError(f"场景文件不存在: {scenario_path}", error_code="SCENARIO_MISSING")
    try:
        raw = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"场景文件不是合法 YAML: {exc}", error_code="SCENARIO_INVALID") from exc
    if not isinstance(raw, dict):
        raise ConfigError("场景文件根节点必须是对象", error_code="SCENARIO_INVALID")
    return raw


def run_demo(
    scenario_path: str | Path = DEFAULT_SCENARIO,
    rules_path: str | Path = DEFAULT_RULES,
    *,
    run_id: str = "RUN-MOCK-0001",
    llm_call_limit: int = 0,
) -> AgentRunResult:
    scenario = load_scenario(scenario_path)
    runner, _ = build_runner(
        scenario, rules_path=rules_path, run_id=run_id, llm_call_limit=llm_call_limit
    )
    return runner.run(
        run_id=run_id,
        target_id=str(scenario.get("target_id", "SYS-MOCK-001")),
        trigger_level=TriggerLevel.T2,
        trigger_source="demo",
    )


def _print_summary(result: AgentRunResult) -> None:
    log = result.log
    ctx = result.context
    print(f"{MOCK_PREFIX} 这是一次模拟运行，不调用真实模型，也不写入正式评测结果。")
    print(f"{MOCK_PREFIX} run_id={log.run_id} terminal_state={log.terminal_state.value}")
    print(f"{MOCK_PREFIX} 规则版本={log.rules_version}  completed_scope={log.completed_scope}")
    print(
        f"{MOCK_PREFIX} 模拟 LLM 调用={log.total_cost.llm_calls}  "
        f"探针调用={log.total_cost.probe_calls}  真实模型调用=0"
    )
    print("阶段：")
    for record in log.stages:
        print(
            f"  - {record.stage.value:<12} executor={record.executor.value:<13} "
            f"status={record.status:<18} llm={record.llm_calls} probe={record.probe_calls}"
        )

    if ctx.incident is not None:
        print(f"Incident: {ctx.incident.incident_id}  refs={ctx.incident.rule_refs}")
    if ctx.recipe is not None:
        print(f"EvalRecipe: {ctx.recipe.recipe_id}  steps={len(ctx.recipe.steps)}")
    if ctx.action_report is not None:
        for step in ctx.action_report.steps:
            print(f"  step {step.step_id} {step.tool:<16} {step.status.value}")
    if ctx.attribution_output is not None:
        attr = ctx.attribution_output.attribution
        rc = attr.root_cause_class.value if attr.root_cause_class else "UNRESOLVED"
        print(f"Attribution: {attr.attribution_id} status={attr.status.value} root_cause={rc}")
        for proposal in ctx.attribution_output.change_proposals:
            print(
                f"ChangeProposal: {proposal.proposal_id} status={proposal.status.value} "
                f"risk={proposal.risk_level.value}（待审批，未执行）"
            )
    if ctx.notes:
        print("运行备注：")
        for note in ctx.notes:
            print(f"  - [{note['stage']}] {note['message']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="OpenKB-Eval EvalAgent 模拟运行（五阶段 Mock 闭环）"
    )
    parser.add_argument("--scenario", default=str(DEFAULT_SCENARIO), help="场景 YAML 路径")
    parser.add_argument("--rules", default=str(DEFAULT_RULES), help="规则 YAML 路径")
    parser.add_argument("--run-id", default="RUN-MOCK-0001", help="运行标识")
    parser.add_argument(
        "--llm-call-limit", type=int, default=0, help="本循环 LLM 调用上限（0=不限）"
    )
    parser.add_argument("--json", action="store_true", help="输出完整运行记录 JSON")
    args = parser.parse_args(argv)

    try:
        result = run_demo(
            scenario_path=args.scenario,
            rules_path=args.rules,
            run_id=args.run_id,
            llm_call_limit=args.llm_call_limit,
        )
    except (ConfigError, OSError) as exc:
        # 配置类错误是「流程性失败」，不是程序崩溃：打印原因并返回 2（README 口径）
        print(f"[CONFIG-ERROR] {exc}", file=sys.stderr)
        return EXIT_FLOW_FAILURE

    _print_summary(result)
    if args.json:
        print(result.log.model_dump_json(indent=2))
    return _EXIT_CODES.get(result.log.terminal_state, EXIT_FLOW_FAILURE)


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    sys.exit(main())
