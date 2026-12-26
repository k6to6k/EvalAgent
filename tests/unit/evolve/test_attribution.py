"""归因阶段级用例：三套结构化夹具 + 真实结构夹具。

覆盖的是**阶段行为**（拿到什么证据、返回什么信号、产出什么对象），
Prompt 文本本身由 ``test_attribution_prompt.py`` 覆盖，不在此重复。

三套夹具对应归因最容易出错的三条边界：
- sufficient：证据指向明确 → SUFFICIENT_EVIDENCE + 1 张提案；
- insufficient：关键步骤能力不支持、存在证据空洞 → INSUFFICIENT_EVIDENCE + 补查项；
- conflict：两条直接证据互相矛盾 → EVIDENCE_CONFLICT 且不生成提案。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from openkb_eval.agent_core.models import (
    ActionReport,
    AgentRunTerminalState,
    AttributionStatus,
    EvidenceRef,
    EvidenceSource,
    Executor,
    Incident,
    IncidentStatus,
    MetricPoint,
    MetricWindowEntry,
    ProposalStatus,
    RecipeStep,
    StepResult,
    StepStatus,
    TriggerType,
)
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.llm.mock_attribution import MockAttributionClient
from openkb_eval.evolve.stages.attribution import AttributionInput, AttributionStage

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "attribution"


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _incident(run_id: str = "RUN-ATTR-1") -> Incident:
    return Incident(
        incident_id=f"INC-{run_id}",
        target_id="SYS-MOCK-001",
        trigger_type=TriggerType.METRIC_DROP,
        triggered_at=utcnow(),
        metric_ids=["recall_in_domain"],
        metric_window=[
            MetricWindowEntry(
                metric_id="recall_in_domain",
                dataset_version="QA-D1@v3.0.0",
                points=[
                    MetricPoint(period="2026-W44", value=0.82, sample_size=200),
                    MetricPoint(period="2026-W45", value=0.61, sample_size=200),
                ],
            )
        ],
        summary="两周下降 21pp",
        status=IncidentStatus.OPEN,
    )


def _step(step_id: int, tool: str, status: StepStatus = StepStatus.OK,
          evidence: list[str] | None = None, error_code: str | None = None) -> StepResult:
    return StepResult(
        step_id=step_id,
        tool=tool,
        status=status,
        evidence_refs=evidence or [],
        error_code=error_code,
        error_message="能力不支持" if status is StepStatus.NOT_SUPPORTED else None,
        is_mock=True,
    )


def _ev(eid: str, source: EvidenceSource, supports: str, summary: str = "") -> EvidenceRef:
    return EvidenceRef(
        evidence_id=eid,
        source=source,
        locator=f"mock://{source.value.lower()}/{eid}",
        supports=supports,
        produced_by_step=1,
        summary=summary,
        is_mock=True,
    )


def _complete_report() -> ActionReport:
    """证据完整：两步都成功，各产出一条证据。"""
    return ActionReport(
        recipe_id="RCP-1",
        steps=[
            _step(1, "probe.retrieve", evidence=["EV-01"]),
            _step(2, "metric.run", evidence=["EV-02"]),
        ],
        evidence=[
            _ev("EV-01", EvidenceSource.PROBE_RAW, "检索命中比例下降"),
            _ev("EV-02", EvidenceSource.METRIC_RESULT, "指标复核与感知窗口一致"),
        ],
    )


def _gapped_report() -> ActionReport:
    """证据空洞：第 2 步能力不支持，缺一条关键证据。"""
    return ActionReport(
        recipe_id="RCP-1",
        steps=[
            _step(1, "probe.retrieve", evidence=["EV-01"]),
            _step(2, "metric.run", evidence=["EV-02"]),
            _step(3, "probe.audit", status=StepStatus.NOT_SUPPORTED, error_code="1004"),
        ],
        evidence=[
            _ev("EV-01", EvidenceSource.PROBE_RAW, "检索命中比例下降"),
            _ev("EV-02", EvidenceSource.METRIC_RESULT, "指标复核与感知窗口一致"),
        ],
        incomplete_reason="第 3 步能力不支持，抽取类证据缺失",
    )


def _run(stage: AttributionStage, report: ActionReport, run_id: str = "RUN-ATTR-1") -> Any:
    ctx = RunContext(
        run_id=run_id,
        target_id="SYS-MOCK-001",
        trigger_level="T2",  # type: ignore[arg-type]
        trigger_source="pytest",
        trigger_time=utcnow(),
        budget=BudgetLedger(),
    )
    ctx.incident = _incident(run_id)
    ctx.action_report = report
    return stage.run(ctx), ctx


def _stage(fixture: str, run_id: str = "RUN-ATTR-1") -> AttributionStage:
    data = _fixture(fixture)
    client = MockAttributionClient(
        data["attribution"], run_id=run_id, proposals=data.get("change_proposals")
    )
    # G3 二次整改：sufficient 夹具含 retrieval_config 提案，必须提供真实检索状态才能通过。
    target_state = {"retrieve_top_k": 5} if fixture == "sufficient_retrieval" else None
    return AttributionStage(
        client,
        AttributionInput(change_log_summary="pytest", target_state=target_state),
    )


# ---------------------------------------------------------------------------
# 1. 充分：给出结论与提案
# ---------------------------------------------------------------------------


def test_sufficient_produces_attribution_and_one_proposal() -> None:
    outcome, ctx = _run(_stage("sufficient_retrieval"), _complete_report())

    assert outcome.status == "ATTRIBUTED"
    assert outcome.signals_replan is False
    assert outcome.terminal_state is None
    output = ctx.attribution_output
    assert output is not None
    assert output.attribution.status is AttributionStatus.SUFFICIENT_EVIDENCE
    assert output.attribution.root_cause_class.value == "RETRIEVAL"
    assert len(output.change_proposals) == 1
    assert output.change_proposals[0].proposal_type.value == "retrieval_config"
    assert output.change_proposals[0].status is ProposalStatus.PENDING


def test_sufficient_evidence_chain_points_at_real_evidence() -> None:
    """归因引用的证据必须真实存在（夹具里的 {first_evidence} 已替换为 EV-01）。"""
    _, ctx = _run(_stage("sufficient_retrieval"), _complete_report())
    cited = {e.evidence_id for e in ctx.attribution_output.attribution.evidence_chain}
    assert cited == {"EV-01"}
    assert cited <= {e.evidence_id for e in ctx.action_report.evidence}


def test_attribution_id_is_system_provided() -> None:
    """夹具写什么 ID 都不算数：以系统给定的 ATTR-{run_id} 为准。"""
    _, ctx = _run(_stage("sufficient_retrieval", run_id="RUN-XYZ"), _complete_report(),
                  run_id="RUN-XYZ")
    assert ctx.attribution_output.attribution.attribution_id == "ATTR-RUN-XYZ"
    assert ctx.attribution_output.attribution.incident_ref == "INC-RUN-XYZ"


# ---------------------------------------------------------------------------
# 2. 不足：这是最容易被误判的一类——没看到异常 ≠ 没问题
# ---------------------------------------------------------------------------


def test_insufficient_returns_signal_with_checks() -> None:
    outcome, ctx = _run(_stage("insufficient"), _gapped_report())

    assert outcome.status == AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value
    assert outcome.signals_replan is True
    assert outcome.terminal_state is None
    attribution = ctx.attribution_output.attribution
    assert attribution.status is AttributionStatus.INSUFFICIENT_EVIDENCE
    assert attribution.needs_further_probe is True
    assert len(attribution.proposed_checks) == 2
    assert attribution.root_cause_class is None, "证据不足时不得强行选根因"
    assert ctx.attribution_output.change_proposals == []


def test_insufficient_prompt_exposes_the_gap() -> None:
    """证据空洞必须在 Prompt 里出现，否则模型会把缺证据读成没发现问题。"""
    from openkb_eval.evolve.stages.attribution_prompt import build_attribution_user_prompt

    packet = build_attribution_user_prompt(
        incident=_incident(), action_report=_gapped_report(), change_log_summary="pytest"
    )
    assert "【本次执行不完整】" in packet
    assert "第 3 步能力不支持" in packet
    assert '"status": "NOT_SUPPORTED"' in packet


def test_missing_evidence_is_explicit() -> None:
    _, ctx = _run(_stage("insufficient"), _gapped_report())
    attribution = ctx.attribution_output.attribution
    assert any("抽取" in item for item in attribution.missing_evidence)


# ---------------------------------------------------------------------------
# 3. 冲突：两条直接证据互斥，不选边
# ---------------------------------------------------------------------------


def test_conflict_does_not_produce_proposal() -> None:
    outcome, ctx = _run(_stage("conflict"), _complete_report())

    assert outcome.signals_replan is True, "冲突同样属于「本轮没有结论」"
    assert outcome.terminal_state is None
    attribution = ctx.attribution_output.attribution
    assert attribution.status is AttributionStatus.EVIDENCE_CONFLICT
    assert attribution.root_cause_class is None
    assert attribution.contradicting_evidence, "冲突必须把反证写出来"
    assert ctx.attribution_output.change_proposals == []


# ---------------------------------------------------------------------------
# 4. Mock 客户端自身的护栏
# ---------------------------------------------------------------------------


def test_mock_client_rejects_evidence_not_in_request() -> None:
    """夹具引用了行动阶段没有产出的证据 ID → 直接报错，避免夹具悄悄失真。"""
    from openkb_eval.agent_core.errors import LLMOutputInvalid

    data = _fixture("sufficient_retrieval")
    data["attribution"]["evidence_chain"][0]["evidence_id"] = "EV-99"
    client = MockAttributionClient(data["attribution"], run_id="RUN-ATTR-1")
    with pytest.raises(LLMOutputInvalid) as exc:
        _run(AttributionStage(client, AttributionInput()), _complete_report())
    assert exc.value.error_code == "MOCK_EVIDENCE_MISSING"


def test_mock_client_records_calls_and_budget() -> None:
    data = _fixture("sufficient_retrieval")
    client = MockAttributionClient(
        data["attribution"], run_id="RUN-ATTR-1", proposals=data["change_proposals"]
    )
    _, ctx = _run(AttributionStage(client, AttributionInput()), _complete_report())
    assert client.call_log == ["attribute_incident"]
    assert ctx.budget.llm_calls == 1


def test_evidence_ids_in_returns_empty_when_section_missing() -> None:
    """请求里没有【证据】分块时返回空集，而不是抛异常。"""
    from openkb_eval.evolve.llm.base import LLMMessage, LLMRequest
    from openkb_eval.evolve.llm.mock_attribution import _evidence_ids_in

    request = LLMRequest(
        task="attribute_incident",
        messages=(LLMMessage(role="system", content="sys"),
                  LLMMessage(role="user", content="【Incident】\n{}")),
        schema_name="AttributionOutput",
    )
    assert _evidence_ids_in(request) == set()


# ---------------------------------------------------------------------------
# 5. 真实结构夹具：字段形态来自 B 的 87 题结果
# ---------------------------------------------------------------------------


def _real_report() -> ActionReport:
    data = _fixture("real_structure_action_report")
    steps = [
        StepResult(
            step_id=s["step_id"], tool=s["tool"], status=StepStatus(s["status"]),
            evidence_refs=s["evidence_refs"], error_code=s["error_code"],
            error_message=s["error_message"], is_mock=s["is_mock"],
        )
        for s in data["steps"]
    ]
    evidence = [
        EvidenceRef(
            evidence_id=e["evidence_id"], source=EvidenceSource(e["source"]),
            locator=e["locator"], supports=e["supports"],
            produced_by_step=e["produced_by_step"], summary=e["summary"], is_mock=True,
        )
        for e in data["evidence"]
    ]
    return ActionReport(
        recipe_id="RCP-REAL", steps=steps, evidence=evidence,
        incomplete_reason=data["incomplete_reason"],
    )


def test_real_structure_report_renders_in_prompt() -> None:
    """真实形态（三态、null 区间、valid_count）必须能被 Prompt 承载。"""
    from openkb_eval.evolve.stages.attribution_prompt import build_attribution_user_prompt

    packet = build_attribution_user_prompt(
        incident=_incident(), action_report=_real_report(), change_log_summary="pytest"
    )
    for token in ('"status": "OK"', '"status": "NOT_SUPPORTED"', 'EV-01', 'EV-02',
                  "answer_correctness", "1004"):
        assert token in packet, f"真实结构未进入 Prompt：{token}"


def test_real_structure_report_matches_fixture_metrics() -> None:
    """夹具里的 N/A 项与 null 区间是刻意保留的，不能被补造成 0。"""
    data = _fixture("real_structure_action_report")
    by_id = {m["metric_id"]: m for m in data["metric_results"]}
    assert by_id["faithfulness"]["status"] == "na"
    assert by_id["faithfulness"]["value"] is None
    assert by_id["answer_correctness"]["confidence_interval"] is None
    assert by_id["recall_in_domain"]["sample"]["valid_count"] == 12


def test_real_structure_report_still_validates() -> None:
    """真实形态的报告交给归因：证据齐全时仍能正常出结论。"""
    outcome, ctx = _run(_stage("sufficient_retrieval"), _real_report())
    assert outcome.status == "ATTRIBUTED"
    assert ctx.attribution_output is not None


def test_sufficient_without_proposal_completes() -> None:
    """归因得出明确结论、但没有安全的改进方向时，允许 0 提案正常结束。"""
    data = _fixture("sufficient_retrieval")
    client = MockAttributionClient(data["attribution"], run_id="RUN-ATTR-1", proposals=[])
    outcome, ctx = _run(AttributionStage(client, AttributionInput()), _complete_report())

    assert outcome.status == "ATTRIBUTED_NO_PROPOSAL"
    assert ctx.attribution_output.change_proposals == []


def test_missing_precondition_aborts() -> None:
    """缺行动结果或 Incident 属于「阶段无法启动」，返回 ABORTED 而不是判断结论。"""
    ctx = RunContext(
        run_id="RUN-ATTR-1",
        target_id="SYS-MOCK-001",
        trigger_level="T2",  # type: ignore[arg-type]
        trigger_source="pytest",
        trigger_time=utcnow(),
        budget=BudgetLedger(),
    )
    outcome = _stage("sufficient_retrieval").run(ctx)
    assert outcome.terminal_state is AgentRunTerminalState.ABORTED
    assert "无法开始" in outcome.message


def test_budget_exhausted_keeps_evidence() -> None:
    """预算耗尽：归因不完整，但必须保留行动阶段证据（不得伪造结论）。"""
    from openkb_eval.evolve.context import BudgetLedger as Ledger

    client = MockAttributionClient(_fixture("sufficient_retrieval")["attribution"],
                                   run_id="RUN-ATTR-1")
    ctx = RunContext(
        run_id="RUN-ATTR-1",
        target_id="SYS-MOCK-001",
        trigger_level="T2",  # type: ignore[arg-type]
        trigger_source="pytest",
        trigger_time=utcnow(),
        # llm_call_limit=0 表示不限；要构造耗尽需给正数上限并先占满配额
        budget=Ledger(llm_call_limit=1),
    )
    ctx.budget.consume_llm_call()
    ctx.incident = _incident()
    ctx.action_report = _complete_report()
    outcome = AttributionStage(client, AttributionInput()).run(ctx)

    assert outcome.terminal_state is AgentRunTerminalState.BUDGET_EXCEEDED
    assert ctx.attribution_output is None
    assert ctx.action_report is not None and ctx.action_report.evidence


def test_structurally_invalid_output_signals_replan() -> None:
    """模型输出结构非法 → 给回边信号（本轮无结论），不抛异常、不伪造结论。"""
    from openkb_eval.agent_core.errors import LLMOutputInvalid
    from openkb_eval.evolve.llm.base import LLMRequest, LLMResponse

    class _BrokenClient:
        model_name = "broken"

        def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
            budget.consume_llm_call()
            return LLMResponse(raw={"attribution": {"hypothesis": "缺必填字段"}}, model="broken")

    outcome, ctx = _run(AttributionStage(_BrokenClient(), AttributionInput()), _complete_report())
    assert outcome.signals_replan is True
    assert outcome.terminal_state is None
    assert ctx.attribution_output is None
    assert any("结构非法" in n.get("message", "") for n in ctx.notes)
    assert not isinstance(outcome, LLMOutputInvalid)


def test_validator_rejection_signals_replan() -> None:
    """确定性校验失败（提案状态被改成非 PENDING）→ 本轮无结论。

    构造方式：模型输出合法、证据也存在，但提案状态不是 PENDING——
    ``AttributionValidator`` 会拒绝「新生成提案直接变成已审批」。
    """
    data = _fixture("sufficient_retrieval")
    proposals = json.loads(json.dumps(data["change_proposals"]))
    proposals[0]["status"] = "APPROVED"
    client = MockAttributionClient(
        data["attribution"], run_id="RUN-ATTR-1", proposals=proposals
    )
    outcome, ctx = _run(AttributionStage(client, AttributionInput()), _complete_report())

    assert outcome.signals_replan is True
    assert outcome.terminal_state is None
    assert ctx.attribution_output is None, "未通过校验的输出不得写入上下文"
    assert any(n.get("error_code") == "ATTRIBUTION_INVALID" for n in ctx.notes)


def test_empty_evidence_report_is_insufficient_not_error() -> None:
    """没有任何证据时，归因应给「不足」信号，而不是崩溃或声称充分。

    注意：Mock 客户端会拒绝「引用不存在的证据」，因此在零证据下它先报
    ``MOCK_EVIDENCE_MISSING``；真实模型在这种情况下会自然给出 INSUFFICIENT_EVIDENCE。
    这里用一份不引用任何证据的「不足」夹具，验证阶段在零证据输入下不崩溃。
    """
    data = _fixture("insufficient")
    data["attribution"]["evidence_chain"] = []
    client = MockAttributionClient(data["attribution"], run_id="RUN-ATTR-1")
    report = ActionReport(recipe_id="RCP-EMPTY", steps=[], evidence=[])
    outcome, ctx = _run(AttributionStage(client, AttributionInput()), report)

    assert outcome.signals_replan is True
    assert outcome.terminal_state is None
    assert ctx.attribution_output is not None
    assert ctx.attribution_output.attribution.status is (
        AttributionStatus.INSUFFICIENT_EVIDENCE
    )


# ---------------------------------------------------------------------------
# 6. 根因与证据类别的对应（§5.4.1 典型证据）
# ---------------------------------------------------------------------------


def test_root_cause_with_matching_evidence_passes() -> None:
    """判 RETRIEVAL 且证据涉及召回/检索 → 通过校验，正常出结论。"""
    report = ActionReport(
        recipe_id="RCP-1",
        steps=[_step(1, "probe.retrieve", evidence=["EV-01"])],
        evidence=[_ev("EV-01", EvidenceSource.PROBE_RAW, "跨域召回命中数下降，检索结果对照显示目标域缺失")],
    )
    outcome, ctx = _run(_stage("sufficient_retrieval"), report)
    assert outcome.status == "ATTRIBUTED"
    assert ctx.attribution_output.attribution.root_cause_class.value == "RETRIEVAL"


def test_root_cause_with_unrelated_evidence_is_degraded() -> None:
    """判 RETRIEVAL 但证据只谈抽取 → 降级为证据不足，不生成提案。"""
    report = ActionReport(
        recipe_id="RCP-1",
        steps=[_step(1, "probe.audit", evidence=["EV-01"])],
        evidence=[_ev("EV-01", EvidenceSource.PROBE_RAW, "抽取结构化符合率与实体数量下降")],
    )
    outcome, ctx = _run(_stage("sufficient_retrieval"), report)

    assert outcome.status == AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value
    assert outcome.signals_replan is True
    assert outcome.terminal_state is None
    assert outcome.extra.get("degraded_from") is not None, "应保留模型原始输出以便追溯"
    attribution = ctx.attribution_output.attribution
    assert attribution.status is AttributionStatus.INSUFFICIENT_EVIDENCE
    assert attribution.root_cause_class is None, "证据撑不住时必须把根因降为空"
    assert attribution.needs_further_probe is True
    assert attribution.proposed_checks, "降级后必须给出可执行的补查项"
    assert ctx.attribution_output.change_proposals == [], "降级后不得保留提案"


def test_change_log_alone_does_not_support_root_cause() -> None:
    """变更记录只能辅助：整条证据链只有 CHANGE_LOG → 不足以支撑根因。"""
    report = ActionReport(
        recipe_id="RCP-1",
        steps=[_step(1, "probe.audit", evidence=["EV-01"])],
        evidence=[
            _ev("EV-01", EvidenceSource.CHANGE_LOG, "变更记录显示检索配置与召回策略调整")
        ],
    )
    outcome, ctx = _run(_stage("sufficient_retrieval"), report)
    assert outcome.status == AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value
    assert ctx.attribution_output.attribution.root_cause_class is None


def test_insufficient_status_skips_root_cause_check() -> None:
    """证据不足时本来就没有根因，不做对应校验（也不会误报）。"""
    outcome, ctx = _run(_stage("insufficient"), _gapped_report())
    assert outcome.signals_replan is True
    assert ctx.attribution_output.attribution.root_cause_class is None


def test_structural_error_is_not_degraded() -> None:
    """结构性问题（提案状态非法）不走降级路径，仍整体拒绝、不写入上下文。"""
    data = _fixture("sufficient_retrieval")
    proposals = json.loads(json.dumps(data["change_proposals"]))
    proposals[0]["status"] = "APPROVED"
    client = MockAttributionClient(
        data["attribution"], run_id="RUN-ATTR-1", proposals=proposals
    )
    outcome, ctx = _run(AttributionStage(client, AttributionInput()), _complete_report())
    assert outcome.signals_replan is True
    assert ctx.attribution_output is None, "结构性错误不应被包装成降级结论"
    assert outcome.extra.get("degraded_from") is None
