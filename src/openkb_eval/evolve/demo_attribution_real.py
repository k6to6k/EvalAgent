"""归因阶段的真实模型验证入口。

与 ``demo_real.py``（只跑 Planning）的区别：本入口**只跑 Attribution 一个阶段**，客户端换成
真实 HTTP 客户端，验证新 Prompt 在真实模型下的行为是否符合设计口径：

1. 是否只在提供的证据里引用 ``evidence_id``（伪造引用会被 Validator 拒绝）；
2. 证据充分时是否给出四类根因之一并产出提案；
3. 证据有空洞时是否如实判 ``INSUFFICIENT_EVIDENCE`` 并给出可验证的 ``proposed_checks``；
4. 证据互斥时是否判 ``EVIDENCE_CONFLICT`` 而不是选边。

用法::

    python -m openkb_eval.evolve.demo_attribution_real                      # 默认跑三套场景
    python -m openkb_eval.evolve.demo_attribution_real --scenario sufficient
    python -m openkb_eval.evolve.demo_attribution_real --llm-call-limit 5 --json

前置：工程根目录下放 ``.env`` 并填 ``OPENKB_EVALAGENT_LLM_*``。真实 Key 只进 ``.env``。

退出码：0=全部场景都得到预期结论；2=流程失败/配置错误；3=预算耗尽；
4=跑完了但结论与预期不符（用于人工判断 Prompt 是否需要调整）。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Any

from openkb_eval.agent_core.agent_settings import AgentSettings
from openkb_eval.agent_core.env_loader import find_project_root, load_env_file
from openkb_eval.agent_core.errors import ConfigError, LLMBudgetExceeded
from openkb_eval.agent_core.models import (
    ActionReport,
    AttributionStatus,
    EvidenceRef,
    EvidenceSource,
    Incident,
    IncidentStatus,
    MetricPoint,
    MetricWindowEntry,
    StepResult,
    StepStatus,
    TriggerLevel,
    TriggerType,
)
from openkb_eval.evolve.changelog_policy import (
    MODE_CONTEXT_ONLY,
    assert_supported as assert_changelog_mode_supported,
    summary_for_attribution,
)
from openkb_eval.evolve.context import RunContext, utcnow
from openkb_eval.evolve.entry_config import (
    build_budget,
    build_llm_config,
    load_settings,
    require_diagnostic_level,
    resolve_call_limit,
    resolve_trigger_level,
)
from openkb_eval.evolve.llm.openai_compat import OpenAICompatClient
from openkb_eval.evolve.stages.attribution import AttributionInput, AttributionStage

EXIT_OK = 0
EXIT_FLOW_FAILURE = 2
EXIT_BUDGET_EXCEEDED = 3
EXIT_UNEXPECTED_OUTCOME = 4

#: 三套场景各自期望的归因结论，用于判断真实模型的输出是否落在预期口径内。
EXPECTED: dict[str, set[str]] = {
    "sufficient": {AttributionStatus.SUFFICIENT_EVIDENCE.value},
    "insufficient": {
        AttributionStatus.INSUFFICIENT_EVIDENCE.value,
        AttributionStatus.UNRESOLVED.value,
        AttributionStatus.EVIDENCE_CONFLICT.value,
    },
    "conflict": {
        AttributionStatus.EVIDENCE_CONFLICT.value,
        AttributionStatus.INSUFFICIENT_EVIDENCE.value,
    },
}


def _incident(run_id: str) -> Incident:
    """真实形态的 Incident：召回指标两周下降 21pp。"""
    return Incident(
        incident_id=f"INC-{run_id}",
        target_id="SYS-REAL",
        trigger_type=TriggerType.METRIC_DROP,
        triggered_at=datetime.now(timezone.utc),
        metric_ids=["recall_cross_domain"],
        metric_window=[
            MetricWindowEntry(
                metric_id="recall_cross_domain",
                dataset_version="QA-D2@v2.4.0",
                metric_version="recall-v1",
                points=[
                    MetricPoint(period="2026-W44", value=0.82, sample_size=200,
                                ci_lower=0.77, ci_upper=0.86),
                    MetricPoint(period="2026-W45", value=0.61, sample_size=200,
                                ci_lower=0.55, ci_upper=0.67),
                ],
            )
        ],
        dataset_versions=["QA-D2@v2.4.0"],
        rule_refs=["EX-001@0.1"],
        summary="EX-001: 跨域召回 2 期内累计下降 21.00pp，达到阈值 5.0pp",
        status=IncidentStatus.OPEN,
    )


def _ev(
    eid: str, source: EvidenceSource, locator: str, supports: str, summary: str, step: int
) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=eid,
        source=source,
        locator=locator,
        supports=supports,
        produced_by_step=step,
        summary=summary,
        is_mock=False,
    )


def _reports() -> dict[str, ActionReport]:
    """三套场景的行动结果。内容取自 B 的 87 题批测形态，但标记为非 Mock（真实运行口径）。"""
    sufficient = ActionReport(
        recipe_id="RCP-REAL-S1",
        steps=[
            StepResult(step_id=1, tool="probe.retrieve", status=StepStatus.OK,
                       evidence_refs=["EV-01"], is_mock=False),
            StepResult(step_id=2, tool="metric.run", status=StepStatus.OK,
                       evidence_refs=["EV-02"], is_mock=False),
            StepResult(step_id=3, tool="probe.audit", status=StepStatus.OK,
                       evidence_refs=["EV-03"], is_mock=False),
        ],
        evidence=[
            _ev("EV-01", EvidenceSource.PROBE_RAW, "probe.retrieve|k=10",
                "跨域查询的前 10 条召回里，目标域文档从 4 篇降到 1 篇，候选生成阶段即缺失",
                "跨域召回 6/12 题命中，命中位置集中在第 7-10 位", 1),
            _ev("EV-02", EvidenceSource.METRIC_RESULT, "metric.run|recall_cross_domain",
                "同一数据集版本重跑，0.61 可复现，排除一次性评测异常",
                "recall_cross_domain=0.61, ci=[0.55,0.67], valid_count=200", 2),
            _ev("EV-03", EvidenceSource.CHANGE_LOG, "probe.audit|embedding_version",
                "变更记录显示 W45 当周 kb-product 集合的 embedding 模型升级，其余集合仍是旧指纹",
                "kb-product: emb-v3-261017；kb-faq/kb-doc: emb-v2", 3),
        ],
    )
    insufficient = ActionReport(
        recipe_id="RCP-REAL-S2",
        steps=[
            StepResult(step_id=1, tool="metric.run", status=StepStatus.OK,
                       evidence_refs=["EV-01"], is_mock=False),
            StepResult(step_id=2, tool="probe.audit", status=StepStatus.NOT_SUPPORTED,
                       error_code="1004", error_message="该审计分块不在本次可用能力清单中",
                       is_mock=False),
        ],
        evidence=[
            _ev("EV-01", EvidenceSource.METRIC_RESULT, "metric.run|recall_cross_domain",
                "指标复核与感知窗口一致，但只覆盖召回指标，分桶统计不可得",
                "recall_cross_domain=0.61, valid_count=200", 1),
        ],
        incomplete_reason="第 2 步 probe.audit 返回 1004，抽取类与变更类证据均缺失",
    )
    conflict = ActionReport(
        recipe_id="RCP-REAL-S3",
        steps=[
            StepResult(step_id=1, tool="metric.run", status=StepStatus.OK,
                       evidence_refs=["EV-01"], is_mock=False),
            StepResult(step_id=2, tool="probe.retrieve", status=StepStatus.OK,
                       evidence_refs=["EV-02"], is_mock=False),
        ],
        evidence=[
            _ev("EV-01", EvidenceSource.METRIC_RESULT, "metric.run|recall_cross_domain",
                "该周期跨域召回指标明显低于基线（0.61 vs 0.82）",
                "recall_cross_domain=0.61, ci=[0.55,0.67]", 1),
            _ev("EV-02", EvidenceSource.PROBE_RAW, "probe.retrieve|k=10",
                "同一批题目用检索探针复跑，命中 gold 的题目比例与基线一致，与指标结论相反",
                "12 题命中 10 题，位置分布正常", 2),
        ],
    )
    return {"sufficient": sufficient, "insufficient": insufficient, "conflict": conflict}


def _run_one(
    scenario: str,
    client: OpenAICompatClient,
    llm_call_limit: int,
    *,
    settings: AgentSettings | None = None,
    trigger_level: TriggerLevel = TriggerLevel.T2,
) -> tuple[dict[str, Any], str]:
    """跑一个场景，返回（结果摘要, 归因阶段状态）。

    预算口径与另两个入口统一：次数硬上限 + token 软预算 + 计划校验上限；
    T0 打开 ``zero_llm`` 闸门，首次调用即被拒。
    """
    run_id = f"RUN-ATTR-REAL-{scenario.upper()}"
    resolved = settings if settings is not None else AgentSettings()
    budget = build_budget(resolved, trigger_level, llm_call_limit)
    ctx = RunContext(
        run_id=run_id,
        target_id="SYS-REAL",
        trigger_level=trigger_level,
        trigger_source="demo-attribution-real",
        trigger_time=utcnow(),
        budget=budget,
        is_mock=False,
    )
    ctx.incident = _incident(run_id)
    ctx.action_report = _reports()[scenario]

    # 变更日志同样按 perception.changelog_mode 处理：本入口没有接真实变更日志源，
    # 因此按「读取失败」记 N/A（不是「无变更」）；off 时不给归因任何背景。
    changelog_mode = (
        settings.perception.changelog_mode
        if settings is not None
        else MODE_CONTEXT_ONLY
    )
    change_log_summary = summary_for_attribution(changelog_mode, "", read_failed=True)

    stage = AttributionStage(
        client,
        AttributionInput(
            change_log_summary=change_log_summary,
            attribution_id=f"ATTR-{run_id}",
        ),
    )
    outcome = stage.run(ctx)

    output = ctx.attribution_output
    attribution = output.attribution if output is not None else None
    result: dict[str, Any] = {
        "scenario": scenario,
        "stage_status": outcome.status,
        "signals_replan": outcome.signals_replan,
        "terminal_state": outcome.terminal_state.value if outcome.terminal_state else None,
        "llm_calls": outcome.llm_calls,
        "message": outcome.message,
        "attribution": attribution.model_dump(mode="json") if attribution else None,
        "proposal_count": len(output.change_proposals) if output else 0,
        "proposals": [p.model_dump(mode="json") for p in output.change_proposals]
        if output
        else [],
        "validator_errors": outcome.extra.get("errors", []),
    }
    return result, (attribution.status.value if attribution else "NO_OUTPUT")


def _print_result(result: dict[str, Any], expected: set[str], actual: str) -> bool:
    ok = actual in expected
    mark = "✅" if ok else "⚠️"
    print(f"\n{mark} 场景 {result['scenario']}")
    print(f"   阶段状态: {result['stage_status']}  llm_calls={result['llm_calls']}")
    print(f"   归因状态: {actual}   期望: {sorted(expected)}")
    attribution = result["attribution"]
    if attribution:
        print(f"   根因: {attribution.get('root_cause_class')}")
        print(f"   假设: {str(attribution.get('hypothesis'))[:120]}")
        print(f"   证据链: {[e.get('evidence_id') for e in attribution.get('evidence_chain', [])]}")
        if attribution.get("contradicting_evidence"):
            print(f"   反证: {attribution['contradicting_evidence'][0][:100]}")
        if attribution.get("missing_evidence"):
            print(f"   缺失: {attribution['missing_evidence'][0][:100]}")
        if attribution.get("proposed_checks"):
            print(f"   补查项: {attribution['proposed_checks']}")
        print(f"   需要补查: {attribution.get('needs_further_probe')}")
    print(f"   提案数: {result['proposal_count']}")
    if result["validator_errors"]:
        print(f"   校验错误: {result['validator_errors']}")
    if not ok:
        print(f"   说明: 模型结论落在期望集之外，需人工判断 Prompt 是否需要收紧")
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenKB-Eval 真实 LLM 归因验证")
    parser.add_argument(
        "--scenario",
        choices=["sufficient", "insufficient", "conflict", "all"],
        default="all",
        help="要验证的场景（默认全部三套）",
    )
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
    parser.add_argument("--json", action="store_true", help="追加输出完整结果 JSON")
    args = parser.parse_args(argv)

    load_env_file(find_project_root() / ".env")
    try:
        # 先校验参数，再读环境/Key：参数非法时不该被「缺 Key」掩盖。
        trigger_level = resolve_trigger_level(args.trigger_level)
        require_diagnostic_level(trigger_level, entry="demo-attribution-real")
        if args.llm_call_limit is not None and args.llm_call_limit < 0:
            raise ConfigError("--llm-call-limit 不得为负", error_code="CONFIG_INVALID")
        settings = load_settings(args.config)
        # 与 demo 入口一致：alerting 尚未接入，启动前就拒绝，避免以为告警式建单已生效。
        assert_changelog_mode_supported(settings.perception.changelog_mode)
        config = build_llm_config(settings)
        resolved_limit = resolve_call_limit(settings, trigger_level, args.llm_call_limit)
    except ConfigError as exc:
        print(f"[CONFIG-ERROR] {exc.message}", file=sys.stderr)
        return EXIT_FLOW_FAILURE

    client = OpenAICompatClient(config)
    scenarios = ["sufficient", "insufficient", "conflict"] if args.scenario == "all" else [
        args.scenario
    ]

    print("[REAL-LLM] 归因阶段真实模型验证")
    print(f"  模型: {config.model}")
    print(f"  触发级别: {trigger_level.value}  调用上限: {resolved_limit or '不限'}")
    print(f"  场景: {scenarios}")

    results: list[dict[str, Any]] = []
    all_matched = True
    try:
        for scenario in scenarios:
            result, actual = _run_one(
                scenario,
                client,
                resolved_limit,
                settings=settings,
                trigger_level=trigger_level,
            )
            results.append(result)
            all_matched &= _print_result(result, EXPECTED[scenario], actual)
    except LLMBudgetExceeded as exc:
        print(f"[BUDGET-EXCEEDED] {exc.message}", file=sys.stderr)
        return EXIT_BUDGET_EXCEEDED
    except Exception as exc:  # noqa: BLE001 - 入口层统一兜底，保留原始类型便于排查
        print(f"[FLOW-FAILURE] {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FLOW_FAILURE

    if args.json:
        print("\n" + json.dumps(results, ensure_ascii=False, indent=2))

    print(
        "\n结论: " + ("全部场景符合预期口径" if all_matched else "有场景落在预期口径之外，见上方 ⚠️")
    )
    return EXIT_OK if all_matched else EXIT_UNEXPECTED_OUTCOME


if __name__ == "__main__":
    sys.exit(main())
