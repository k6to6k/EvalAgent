"""真实 LLM 接入验证入口：用 ``OpenAICompatClient`` 调真实模型生成 ``EvalRecipe``。

与 ``evolve/demo.py``（Mock 闭环）的区别：本入口**只跑 Planning 一个阶段**，且客户端
换成真实 HTTP 客户端（不传 ``transport``），真正调用 ``OPENKB_EVALAGENT_LLM_*`` 配置的模型。

用法::

    python -m openkb_eval.evolve.demo_real                  # 读 .env + 默认内置 Incident
    python -m openkb_eval.evolve.demo_real --llm-call-limit 5
    python -m openkb_eval.evolve.demo_real --json           # 追加输出 EvalRecipe JSON

前置：工程根目录下放 ``.env``（复制 ``.env.example`` 改名为 ``.env`` 并填真实值），或
直接 export ``OPENKB_EVALAGENT_LLM_BASE_URL / API_KEY / MODEL``。真实 Key 只进 ``.env``，
不得写入 ``.env.example``、源码或文档。

退出码：0=拿到通过校验的 EvalRecipe；2=流程失败/配置错误；3=预算耗尽。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from openkb_eval.agent_core.agent_settings import AgentSettings
from openkb_eval.agent_core.env_loader import find_project_root, load_env_file
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import (
    Incident,
    IncidentStatus,
    MetricPoint,
    MetricWindowEntry,
    TriggerLevel,
    TriggerType,
)
from openkb_eval.evolve.context import RunContext, utcnow
from openkb_eval.evolve.entry_config import (
    build_budget,
    build_llm_config,
    load_settings,
    require_diagnostic_level,
    resolve_trigger_level,
)
from openkb_eval.evolve.llm.openai_compat import OpenAICompatClient
from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage
from openkb_eval.evolve.tools.mock_tools import build_mock_registry

EXIT_OK = 0
EXIT_FLOW_FAILURE = 2
EXIT_BUDGET_EXCEEDED = 3


def _demo_incident() -> Incident:
    """内置一个真实形态的 Incident（字段与 §8.1.1 一致），供真实模型生成计划。"""
    return Incident(
        incident_id="INC-REAL-001",
        target_id="SYS-REAL",
        trigger_type=TriggerType.METRIC_DROP,
        triggered_at=datetime.now(timezone.utc),
        metric_ids=["recall_cross_domain"],
        metric_window=[
            MetricWindowEntry(
                metric_id="recall_cross_domain",
                dataset_version="QA-D2@v2.4.0",
                points=[
                    MetricPoint(period="2026-W40", value=0.862, sample_size=240),
                    MetricPoint(period="2026-W41", value=0.841, sample_size=238),
                    MetricPoint(period="2026-W42", value=0.778, sample_size=236),
                ],
            )
        ],
        dataset_versions=["QA-D2@v2.4.0"],
        rule_refs=["EX-001@0.1"],
        summary="EX-001: 跨域召回 3 期内累计下降 8.40pp，达到阈值 5.0pp",
        status=IncidentStatus.OPEN,
    )


def run_real_planning(
    llm_call_limit: int | None = None,
    *,
    settings: AgentSettings | None = None,
    trigger_level: TriggerLevel = TriggerLevel.T2,
) -> RunContext:
    """读 .env → 建真实客户端 → 用真实 Incident 调 Planning，返回含 ``ctx.recipe`` 的上下文。

    ``trigger_level`` 决定默认预算（显式传参仍优先），与 Mock 入口同口径。
    T0 不启动诊断闭环（§1.3.1），本入口直接拒绝而非跑完再由预算闸门拦下。
    """
    require_diagnostic_level(trigger_level, entry="demo-real")
    # 先校验参数，再读环境/配置：参数本身非法时不该被「缺 Key」掩盖，
    # 也让三入口对同一错误的报错顺序一致（本函数可被库调用，不经过 CLI）。
    if llm_call_limit is not None and llm_call_limit < 0:
        raise ConfigError("--llm-call-limit 不得为负", error_code="CONFIG_INVALID")
    load_env_file(find_project_root() / ".env")
    settings = settings if settings is not None else load_settings(None)
    config = build_llm_config(settings)

    registry, _tools = build_mock_registry({})
    budget = build_budget(settings, trigger_level, llm_call_limit)
    # T0 恒为 0 → zero_llm 闸门会在首次调用前抛出 LLM_NOT_ALLOWED_FOR_LEVEL。
    ctx = RunContext(
        run_id="RUN-REAL-0001",
        target_id="SYS-REAL",
        trigger_level=trigger_level,
        trigger_source="demo-real",
        trigger_time=utcnow(),
        budget=budget,
        is_mock=False,
    )
    ctx.incident = _demo_incident()

    stage = PlanningStage(
        client=OpenAICompatClient(config),
        registry=registry,
        data=PlanningInput(
            available_tools=tuple(spec.name for spec in registry.list_specs()),
            capability_summary={
                "probe.audit": "available",
                "probe.retrieve": "available",
                "metric.run": "available",
            },
        ),
        # 与 Mock 入口同口径：禁止前缀与探针上限都来自同一份配置，
        # 否则真实验证跑出来的计划不受配置约束，校验也就失去意义。
        forbidden_tool_prefixes=settings.planning.forbidden_tool_prefixes,
        max_probe_steps=settings.planning.max_probe_steps,
    )
    try:
        outcome = stage.run(ctx)
    finally:
        pass

    ctx.add_note(
        "planning",
        f"真实模型调用完成：status={outcome.status}",
        status=outcome.status,
        detail_message=outcome.message,
        llm_calls=outcome.llm_calls,
    )
    return ctx


def _print_result(ctx: RunContext) -> None:
    print("[REAL-LLM] 真实模型 Planning 调用结果：")
    notes = [n for n in ctx.notes if n.get("stage") == "planning"]
    if notes:
        n = notes[-1]
        print(f"  status={n.get('status')}  llm_calls={n.get('llm_calls')}")
        print(f"  message={n.get('message')}")
    if ctx.recipe is not None:
        print(f"  EvalRecipe: recipe_id={ctx.recipe.recipe_id}  steps={len(ctx.recipe.steps)}")
        for step in ctx.recipe.steps:
            print(
                f"    step {step.step_id}: {step.tool}  purpose={step.purpose!r} "
                f"expected_evidence={step.expected_evidence!r}"
            )
    else:
        print("  （未得到通过校验的 EvalRecipe）")


def _write_recipe_file(ctx: RunContext, output_dir: str | None) -> str | None:
    """把 ``ctx.recipe`` 落盘为 JSON 文件，返回写入的绝对路径；未指定目录或无计划则返回 ``None``。"""
    if output_dir is None or ctx.recipe is None:
        return None
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    # 文件名用 recipe_id，避免多次运行互相覆盖；recipe_id 可能含路径分隔符，做一次清洗
    safe_id = ctx.recipe.recipe_id.replace("/", "_").replace("\\", "_")
    path = out / f"{safe_id}.json"
    path.write_text(ctx.recipe.model_dump_json(indent=2), encoding="utf-8")
    return str(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenKB-Eval 真实 LLM Planning 验证")
    parser.add_argument(
        "--llm-call-limit",
        type=int,
        default=None,
        help="本循环 LLM 调用上限；省略时按配置或触发级别默认",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Agent 配置文件路径；省略时读 config/agent.yaml，文件不存在则用内置默认",
    )
    parser.add_argument(
        "--trigger-level",
        default="T2",
        choices=[level.value for level in TriggerLevel],
        help="触发级别（决定默认预算；默认 T2；T0 不允许发起 LLM 调用）",
    )
    parser.add_argument("--json", action="store_true", help="追加输出 EvalRecipe JSON")
    parser.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="把 EvalRecipe 落盘为 JSON 的目录（默认不写文件；如 ./results）",
    )
    args = parser.parse_args(argv)

    try:
        ctx = run_real_planning(
            args.llm_call_limit,
            settings=load_settings(args.config),
            trigger_level=resolve_trigger_level(args.trigger_level),
        )
    except ConfigError as exc:
        print(f"[CONFIG-ERROR] {exc}", file=sys.stderr)
        return EXIT_FLOW_FAILURE

    _print_result(ctx)
    if args.json and ctx.recipe is not None:
        print(ctx.recipe.model_dump_json(indent=2))

    written = _write_recipe_file(ctx, args.output_dir)
    if written:
        print(f"[SAVED] EvalRecipe 已写入: {written}")

    if ctx.recipe is None:
        return EXIT_FLOW_FAILURE
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    sys.exit(main())
