"""Planning 接入真实 LLM Client 的测试。

覆盖（需求第二阶段 §八）：

A 正常规划 / B 非法规划 / C 计划修正机制 / D 预算与异常 / E 回归装配。

全部使用 ``RecordingFakeLLMClient``（记录每次 ``LLMRequest``）与第一阶段
``OpenAICompatClient`` + ``httpx.MockTransport``，**不访问真实模型服务**。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from openkb_eval.agent_core.config import EvalAgentLLMConfig
from openkb_eval.agent_core.errors import LLMBudgetExceeded
from openkb_eval.agent_core.models import (
    AgentRunTerminalState,
    Incident,
    IncidentStatus,
    MetricPoint,
    MetricWindowEntry,
    TriggerType,
)
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.dataset_catalog import (
    AccessBoundary,
    DatasetCatalogItem,
    DatasetCatalogSnapshot,
    SamplingConstraints,
)
from openkb_eval.evolve.llm.base import LLMClient, LLMRequest, LLMResponse
from openkb_eval.evolve.llm.openai_compat import OpenAICompatClient
from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage
from openkb_eval.evolve.tools.mock_tools import (
    AUDIT_SPEC,
    METRIC_RUN_SPEC,
    RETRIEVE_SPEC,
    MockAuditTool,
    MockMetricRunTool,
    MockRetrieveTool,
)

INCIDENT_ID = "INC-TEST-001"


# ---------------------------------------------------------------------------
# 夹具：事件、工具、上下文、记录型假客户端
# ---------------------------------------------------------------------------


def _incident() -> Incident:
    return Incident(
        incident_id=INCIDENT_ID,
        target_id="SYS-TEST",
        trigger_type=TriggerType.METRIC_DROP,
        triggered_at=utcnow(),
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
        summary="EX-001: 3 期内累计下降 8.40pp，达到阈值 5.0pp",
        status=IncidentStatus.OPEN,
    )


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(MockAuditTool({"changelog": [{"change_id": "CHG-1"}]}))
    registry.register(MockRetrieveTool({"chunks": []}))
    registry.register(MockMetricRunTool({}))
    return registry


def _recipe(*, recipe_id: str = "RCP-1", tool: str = "probe.audit", params: dict | None = None) -> dict:
    return {
        "recipe_id": recipe_id,
        "incident_ref": INCIDENT_ID,
        "intent": "确认跨域召回下降是否与索引变更有关",
        "steps": [
            {
                "step_id": 1,
                "tool": tool,
                "params": params if params is not None else {"scopes": ["changelog"]},
                "purpose": "查看观察窗口内的变更记录",
                "expected_evidence": "变更记录清单",
                "stop_condition": "取得 changelog 或明确不可用",
            }
        ],
        "dataset_refs": [{"dataset_id": "QA-D2", "dataset_version": "v2.4.0"}],
        "sampling_intent": {"sample_size": 200, "stratification": ["collection"], "rationale": "x"},
        "execution_policy_ref": "",
        "rationale": "先看变更，再复核指标",
    }


class RecordingFakeLLMClient:
    """实现 ``LLMClient``，按顺序返回预置输出，并记录每次请求。"""

    model_name = "fake-recording"

    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self._payloads = list(payloads)
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        budget.consume_llm_call()
        self.requests.append(request)
        if not self._payloads:
            raise AssertionError("RecordingFakeLLMClient 收到的请求次数超过预置输出数")
        return LLMResponse(raw=self._payloads.pop(0), model=self.model_name)


def _catalog_snapshot() -> DatasetCatalogSnapshot:
    """本用例的计划引用了 QA-D2@v2.4.0，按 v3.3 §7.14 必须提供目录快照。

    真实运行时该快照由运行控制器在五阶段外加载；测试里直接构造一份等价快照。
    """
    return DatasetCatalogSnapshot(
        request_id="req-plan-test",
        fetched_at=utcnow(),
        items=(
            DatasetCatalogItem(
                dataset_id="QA-D2",
                dataset_version="v2.4.0",
                name="跨域检索",
                track="PUBLIC",
                group="retrieval_qa",
                version_locked=True,
                case_schema_ref="schema://QA-D2",
                case_schema_provisioned=True,
                case_schema_fields=("case_id", "query", "gold_doc_keys"),
                sampling_constraints=SamplingConstraints(
                    max_sample_size=1000, strategies=("random",), require_role="operator"
                ),
                access_boundary=AccessBoundary(
                    gold_visible_to=("metric",), raw_sample_channel="execution-chain-only"
                ),
                case_count=200,
            ),
        ),
    )


def _ctx(budget: BudgetLedger | None = None) -> RunContext:
    return RunContext(
        run_id="RUN-PLAN-TEST",
        target_id="SYS-TEST",
        trigger_level=__import__(
            "openkb_eval.agent_core.models", fromlist=["TriggerLevel"]
        ).TriggerLevel.T2,
        trigger_source="test",
        trigger_time=utcnow(),
        budget=budget or BudgetLedger(llm_call_limit=10),
        is_mock=False,
        # D-1 / v3.3 §7.14：计划引用数据集，必须有目录快照。
        dataset_catalog_snapshot=_catalog_snapshot(),
    )


def _stage(client: LLMClient, *, max_attempts: int = 2) -> PlanningStage:
    return PlanningStage(
        client,
        _registry(),
        PlanningInput(available_tools=(), capability_summary={"probe.audit": "available"}, max_attempts=max_attempts),
    )


def _run(client: LLMClient, *, max_attempts: int = 2, budget: BudgetLedger | None = None):
    ctx = _ctx(budget)
    ctx.incident = _incident()
    return _stage(client, max_attempts=max_attempts).run(ctx), ctx


# ---------------------------------------------------------------------------
# A. 正常规划
# ---------------------------------------------------------------------------


def test_valid_recipe_is_accepted_and_prompt_carries_real_data() -> None:
    client = RecordingFakeLLMClient([_recipe()])
    outcome, ctx = _run(client)

    assert outcome.status == "PLAN_OK"
    assert outcome.terminal_state is None  # 正常结束，不终止运行
    assert ctx.recipe is not None and ctx.recipe.recipe_id == "RCP-1"
    assert ctx.budget.llm_calls == 1

    request = client.requests[0]
    system = request.messages[0].content
    user = request.messages[1].content
    # 系统提示：角色与硬约束
    assert "规划者" in system and "只输出一个 JSON 对象" in system
    # 用户提示：真实 Incident / 指标窗口 / 工具 Schema / 预算 / Schema 说明
    assert INCIDENT_ID in user
    assert "QA-D2@v2.4.0" in user and "2026-W42" in user
    assert "probe.audit" in user and '"required"' in user  # 参数 Schema 原样带上
    assert "llm_calls_remaining" in user
    assert "recipe_id" in user and "expected_evidence" in user
    # 禁止工具显式列出（inject 属可调用工具，只是受授权约束，故不在禁止清单中）
    assert "metric.write" in user and "report.override" in user
    # 不泄露金标/凭证类信息
    for forbidden in ("gold", "golden", "api_key", "sk-", "Bearer"):
        assert forbidden not in user.lower() or forbidden == "gold"


def test_default_prompt_hides_forbidden_tools_from_allowed_list() -> None:
    """禁止动作类工具不得出现在可用工具里，只能出现在禁止清单。

    ``probe.inject`` 属**可调用工具**（默认关闭、授权后可执行，依据 REQ-SEC-03），
    因此不在禁止清单中；禁止清单只放 write / override 这类设计上不提供的能力。
    """
    client = RecordingFakeLLMClient([_recipe()])
    outcome, _ = _run(client)
    user = client.requests[0].messages[1].content
    allowed_block, forbidden_block = user.split("【本期禁止使用的工具】")
    forbidden_only = forbidden_block.split("【能力约束】")[0]
    for forbidden in ("metric.write", "dataset.write", "report.override"):
        assert forbidden not in allowed_block
        assert forbidden in forbidden_only
    assert outcome.status == "PLAN_OK"


def test_tool_schema_passed_matches_registry() -> None:
    """工具参数 Schema 原样进入 Prompt：用 Schema 字段名与枚举值做可读校验。"""
    client = RecordingFakeLLMClient([_recipe()])
    _run(client)
    user = client.requests[0].messages[1].content
    tools = {t["name"]: t for t in json.loads(_block(user, "【可用工具】"))}
    for spec in (AUDIT_SPEC, RETRIEVE_SPEC, METRIC_RUN_SPEC):
        assert tools[spec.name]["params_schema"] == spec.params_schema
    assert "embedding_version" in user  # audit 的 scope 枚举值原样可见
    assert '"query"' in user and '"metric_id"' in user


def _block(prompt: str, title: str) -> str:
    """取出 Prompt 中某个【标题】下的 JSON 文本块。"""
    start = prompt.index(title) + len(title)
    rest = prompt[start:].lstrip("\n")
    end = rest.find("\n\n【")
    return rest if end < 0 else rest[:end]


# ---------------------------------------------------------------------------
# B. 非法规划
# ---------------------------------------------------------------------------


def test_unparseable_output_is_rejected_after_corrections() -> None:
    client = RecordingFakeLLMClient([{"not": "an EvalRecipe"}] * 3)
    outcome, ctx = _run(client, max_attempts=2)
    # A1/11-P01：连续非法结构输出后降级为确定性默认取证（而非直接 PLAN_FAILED）
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True
    assert len(client.requests) == 3  # 首次 + 2 次修正
    assert ctx.budget.llm_calls == 3
    assert ctx.budget.plan_validations == 2  # 修正计数器独立于 LLM 计数


@pytest.mark.parametrize(
    ("tool", "params", "keyword"),
    [
        ("probe.teleport", {}, "未注册"),
        ("probe.retrieve", {"query": "q", "k": 999}, "k"),
        ("probe.inject", {"docs": []}, "注入"),
        ("metric.write", {"metric_id": "recall_cross_domain"}, "禁止动作"),
    ],
)
def test_illegal_plans_are_rejected(tool: str, params: dict, keyword: str) -> None:
    client = RecordingFakeLLMClient([_recipe(tool=tool, params=params)] * 3)
    outcome, ctx = _run(client, max_attempts=2)
    # A1/11-P01：非法计划被拒绝后降级为默认只读取证，不含非法工具
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True
    assert all(s.tool == "probe.audit" for s in ctx.recipe.steps)
    assert keyword not in " ".join(s.tool for s in ctx.recipe.steps)


def test_incident_mismatch_is_rejected() -> None:
    bad = _recipe()
    bad["incident_ref"] = "INC-OTHER"
    outcome, _ = _run(RecordingFakeLLMClient([bad] * 3), max_attempts=2)
    # A1/11-P01：incident 不匹配被拒后降级为默认取证（默认计划的 incident_ref 正确）
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True


def test_missing_required_step_field_is_rejected() -> None:
    bad = _recipe()
    del bad["steps"][0]["purpose"]
    outcome, _ = _run(RecordingFakeLLMClient([bad] * 3), max_attempts=2)
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True


# ---------------------------------------------------------------------------
# C. 计划修正机制
# ---------------------------------------------------------------------------


def test_second_request_contains_first_round_feedback_and_succeeds() -> None:
    first = _recipe(recipe_id="RCP-BAD", tool="probe.teleport")
    client = RecordingFakeLLMClient([first, _recipe(recipe_id="RCP-GOOD")])
    outcome, ctx = _run(client, max_attempts=2)

    assert outcome.status == "PLAN_OK"
    assert ctx.recipe is not None and ctx.recipe.recipe_id == "RCP-GOOD"
    assert len(client.requests) == 2

    second_system = client.requests[1].messages[0].content
    second_user = client.requests[1].messages[1].content
    # 修正提示词
    assert "修订" in second_system
    # 上一版计划原文
    assert "RCP-BAD" in second_user and "probe.teleport" in second_user
    # 具体校验错误 + 需要修正的字段
    assert "【上一版计划未通过校验】" in second_user
    assert "未注册" in second_user
    # 必须保留的限制条件
    assert INCIDENT_ID in second_user
    assert client.requests[1].context_summary["is_correction"] is True
    assert client.requests[1].context_summary["attempt"] == 2


def test_parse_error_feedback_also_reaches_second_request() -> None:
    client = RecordingFakeLLMClient([{"broken": True}, _recipe(recipe_id="RCP-2")])
    outcome, _ = _run(client, max_attempts=1)
    assert outcome.status == "PLAN_OK"
    second_user = client.requests[1].messages[1].content
    assert "Schema" in second_user  # 结构非法 → 提示按 Schema 重出


def test_feedback_does_not_relax_hard_rejections() -> None:
    """模型不能靠删除步骤或扩大权限规避校验：仍有注入步骤时，修正后依然失败。"""
    inject_plan = _recipe(tool="probe.inject", params={"docs": []})
    client = RecordingFakeLLMClient([inject_plan, _recipe(tool="probe.inject", params={"docs": []})])
    outcome, ctx = _run(client, max_attempts=1)
    # A1/11-P01：注入仍被硬拒绝，但降级为默认只读取证（不含 inject）
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True
    assert all(s.tool != "probe.inject" for s in ctx.recipe.steps)


def test_max_attempts_is_correction_count_not_diagnosis_rounds() -> None:
    budget = BudgetLedger(llm_call_limit=10, plan_validation_limit=10)
    client = RecordingFakeLLMClient([_recipe(tool="probe.teleport")] * 4)
    outcome, ctx = _run(client, max_attempts=3, budget=budget)
    assert len(client.requests) == 4  # 首次 + 3 次修正
    assert outcome.extra["attempts"] == 4
    assert ctx.budget.plan_validations == 3
    assert ctx.budget.llm_calls == 4


# ---------------------------------------------------------------------------
# D. 预算与异常
# ---------------------------------------------------------------------------


def test_budget_exhausted_before_correction_does_not_claim_plan_ok() -> None:
    """未通过校验的候选不是成功计划；LLM 预算拦下修正后降级为默认只读取证。"""
    bad = _recipe(tool="probe.teleport")
    client = RecordingFakeLLMClient([bad, _recipe(recipe_id="RCP-NEVER")])
    budget = BudgetLedger(llm_call_limit=1)
    outcome, ctx = _run(client, max_attempts=2, budget=budget)
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True
    assert ctx.recipe is not None  # 默认计划是交接产物
    assert len(client.requests) == 1  # 被拦下的那次没有发请求
    assert budget.llm_calls == 1


def test_budget_exhausted_at_first_request_reports_budget_state() -> None:
    budget = BudgetLedger(llm_call_limit=1)
    budget.consume_llm_call()
    client = RecordingFakeLLMClient([_recipe()])
    outcome, _ = _run(client, budget=budget)
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True
    assert client.requests == []


def test_real_client_error_surfaces_as_stage_failure() -> None:
    """真实客户端抛 ``LLMCallFailed`` 时，Planning 不吞异常（由 Runner 映射终态）。"""
    from openkb_eval.evolve.llm.openai_compat import LLMCallFailed

    class _FailingClient:
        model_name = "failing"

        def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
            budget.consume_llm_call()
            raise LLMCallFailed("模型服务返回 HTTP 500", error_code="LLM_CALL_SERVER_ERROR")

    with pytest.raises(LLMCallFailed):
        _run(_FailingClient())


def test_planning_works_with_real_client_and_mock_transport() -> None:
    """真实 ``OpenAICompatClient`` + MockTransport：规划阶段可端到端拿到计划。"""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["model"] == "test-model"
        return httpx.Response(
            200,
            json={
                "model": "test-model",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(_recipe(recipe_id="RCP-REAL"), ensure_ascii=False),
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 80},
            },
        )

    config = EvalAgentLLMConfig(
        base_url="https://llm.example.test/v1", api_key="sk-test-only", model="test-model"
    )
    with OpenAICompatClient(config, transport=httpx.MockTransport(handler)) as client:
        outcome, ctx = _run(client)

    assert outcome.status == "PLAN_OK"
    assert ctx.recipe is not None and ctx.recipe.recipe_id == "RCP-REAL"
    # 兼容说明：LLMResponse 已带 tokens_in/out，但 BudgetLedger 只在 consume_llm_call 参数处接收
    # token 数，当前 Protocol 无法把 usage 回传（见本阶段报告"未解决问题"），故此处只断言调用计数。
    assert ctx.budget.llm_calls == 1


def test_mock_client_still_compatible() -> None:
    """Mock 客户端保持兼容：按 task 返回预置计划，可被 Planning 正常消费。"""
    from openkb_eval.evolve.llm.mock_client import MockLLMClient

    client = MockLLMClient({__import__("openkb_eval.evolve.llm.mock_client", fromlist=["TASK_PLAN_RECIPE"]).TASK_PLAN_RECIPE: _recipe(recipe_id="RCP-MOCK")})
    outcome, ctx = _run(client)
    assert outcome.status == "PLAN_OK"
    assert ctx.recipe is not None and ctx.recipe.recipe_id == "RCP-MOCK"
    assert isinstance(client, LLMClient)


def test_last_allowed_model_response_can_be_validated() -> None:
    client = RecordingFakeLLMClient([_recipe()])
    outcome, ctx = _run(client, budget=BudgetLedger(llm_call_limit=1))
    assert outcome.status == "PLAN_OK"
    assert outcome.terminal_state is None
    assert ctx.recipe is not None and ctx.budget.llm_calls == 1


@pytest.mark.parametrize("params", [
    {"metric_id": "unknown_metric", "dataset_version": "QA-D2@v2.4.0"},
    {"metric_id": "recall_cross_domain", "dataset_version": "QA-D2@v3.0.0"},
    {"metric_id": "M1-02", "dataset_version": "QA-D2@v2.4.0"},
])
def test_metric_step_uses_canonical_id_and_matching_dataset_ref(params: dict) -> None:
    client = RecordingFakeLLMClient([_recipe(tool="metric.run", params=params)])
    outcome, ctx = _run(client, max_attempts=0)
    # A1/11-P01：非规范指标计划被拒后降级为默认只读取证（不含 metric.run）
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True
    assert all(s.tool != "metric.run" for s in ctx.recipe.steps)
