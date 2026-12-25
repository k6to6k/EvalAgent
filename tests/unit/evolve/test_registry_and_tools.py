"""工具注册与调用准入测试。

对应 v3.0 §3.5.2（硬性拒绝）、§7.6（调用须同时满足注册 / 参数 / 授权）、
§8.2.1（ToolSpec 显式登记副作用与授权要求）。
"""

from __future__ import annotations

import pytest

from openkb_eval.agent_core.errors import AgentErrorKind, RegistryError, ToolCallFailed, ToolCallRejected
from openkb_eval.agent_core.models import ToolSideEffect
from openkb_eval.agent_core.tool_result import ToolOutput
from openkb_eval.evolve.stages.action import _ERROR_CODE_TO_STATUS
from openkb_eval.evolve.tools.mock_tools import (
    ALL_TOOL_NAMES,
    FORBIDDEN_TOOL_NAMES,
    INJECT_SPEC,
    MockAuditTool,
    build_mock_registry,
)


def test_registry_contains_all_eleven_tools() -> None:
    """注册表应包含设计方案 v3.2 §8.2 的**全部 11 个可调用工具**。"""
    registry, _ = build_mock_registry({})
    names = {spec.name for spec in registry.list_specs()}
    assert names == set(ALL_TOOL_NAMES)
    assert len(names) == 11
    # inject / rollback 属于可调用工具（默认关闭、授权后可执行），应当注册
    assert "probe.inject" in names
    assert "probe.rollback" in names


def test_forbidden_tools_are_never_registered() -> None:
    """§8.2.3 / §8.2.4 / §7.11：write / override / sample 类能力设计上不提供，永不注册。"""
    registry, _ = build_mock_registry({})
    names = {spec.name for spec in registry.list_specs()}
    for forbidden in FORBIDDEN_TOOL_NAMES:
        assert forbidden not in names, f"禁止项 {forbidden} 不应出现在注册表中"
    assert not any(spec.name.startswith("metric.write") for spec in registry.list_specs())


def test_unimplemented_tool_returns_1004_not_supported() -> None:
    """未实现工具必须如实报告 1004，不得伪造成功。"""
    registry, _ = build_mock_registry({})
    tool = registry.get("probe.query")
    with pytest.raises(ToolCallFailed) as exc_info:
        tool.invoke({"question": "测试问题"})
    assert exc_info.value.error_code == "1004"


def test_unimplemented_tool_maps_to_not_supported_status() -> None:
    """1004 经行动阶段映射为 StepStatus.NOT_SUPPORTED（而非 FAILED）——「不支持 ≠ 失败」。"""
    from openkb_eval.agent_core.models import StepStatus

    registry, _ = build_mock_registry({})
    tool = registry.get("dataset.list")
    try:
        tool.invoke({})
    except ToolCallFailed as exc:
        status = _ERROR_CODE_TO_STATUS.get(str(exc.error_code), StepStatus.FAILED)
    else:  # pragma: no cover - 未实现工具不应成功
        raise AssertionError("未实现工具不应返回成功")
    assert status is StepStatus.NOT_SUPPORTED


def test_inject_requires_operation_authorization_not_registration_error() -> None:
    """inject 已注册；未授权时被拒的理由是 NOT_AUTHORIZED（授权问题），不是未注册。"""
    registry, _ = build_mock_registry({})
    with pytest.raises(ToolCallRejected) as exc_info:
        registry.check_callable("probe.inject", {"docs": []})
    assert exc_info.value.error_code == "NOT_AUTHORIZED"


def test_unknown_tool_is_rejected_before_execution() -> None:
    registry, _ = build_mock_registry({})
    with pytest.raises(ToolCallRejected) as exc_info:
        registry.check_callable("probe.teleport", {})
    assert exc_info.value.error_code == "TOOL_NOT_REGISTERED"


def test_invalid_params_are_rejected() -> None:
    registry, _ = build_mock_registry({})
    with pytest.raises(ToolCallRejected) as exc_info:
        registry.check_callable("probe.audit", {"scopes": ["not-a-scope"]})
    assert exc_info.value.error_code == "INVALID_PARAMS"
    assert "scopes" in exc_info.value.message


def test_missing_required_param_is_rejected() -> None:
    registry, _ = build_mock_registry({})
    with pytest.raises(ToolCallRejected):
        registry.check_callable("probe.retrieve", {"k": 3})


def test_out_of_range_param_is_rejected() -> None:
    registry, _ = build_mock_registry({})
    with pytest.raises(ToolCallRejected):
        registry.check_callable("probe.retrieve", {"query": "q", "k": 500})


def test_inject_requires_operation_authorization() -> None:
    """§8.2.2 / R-8：注入需授权；未授权一律拒绝。"""
    registry, _ = build_mock_registry({})
    from openkb_eval.agent_core.registry import ToolRegistry

    inject_tool = type(
        "InjectTool",
        (),
        {"spec": INJECT_SPEC, "invoke": lambda self, params: {"ok": True}},
    )()
    registry2 = ToolRegistry()
    registry2.register(inject_tool)
    with pytest.raises(ToolCallRejected) as exc_info:
        registry2.check_callable("probe.inject", {"docs": []})
    assert exc_info.value.error_code == "NOT_AUTHORIZED"


def test_duplicate_registration_is_rejected() -> None:
    registry, _ = build_mock_registry({})
    with pytest.raises(RegistryError):
        registry.register(MockAuditTool({}))


def test_rejection_is_not_a_plan_validation_error() -> None:
    """准入拒绝有自己的错误类别，不再借用「计划校验失败」。"""
    registry, _ = build_mock_registry({})
    with pytest.raises(ToolCallRejected) as exc_info:
        registry.check_callable("probe.audit", {"scopes": ["changelog"], "extra": 1})
    assert exc_info.value.kind is AgentErrorKind.TOOL_CALL_REJECTED


def test_mock_audit_reports_missing_scopes_explicitly() -> None:
    """§8.2.2：未授权 / 不可用 scope 返回 null，必须显式记录缺失，不能当作「无变化」。"""
    tool = MockAuditTool({"changelog": []})
    result = tool.invoke({"scopes": ["changelog", "acl_model"]})
    # 契约：invoke() 返回结构化 ToolOutput，而不是裸 dict（见 core/registry.Tool）
    assert isinstance(result, ToolOutput)
    assert result.ok is True
    assert result.payload["missing_scopes"] == ["acl_model"]
    assert result.payload["is_mock"] is True
    assert result.is_mock is True


def test_tool_failure_keeps_error_and_does_not_fake_success() -> None:
    """§4.4：失败必须保留错误信息，不得返回伪造的成功结果。"""
    from openkb_eval.evolve.tools.mock_tools import FaultyProbeAuditTool

    tool = FaultyProbeAuditTool()
    with pytest.raises(ToolCallFailed) as exc_info:
        tool.invoke({"scopes": ["changelog"]})
    # 错误码统一为字符串，便于 StepResult.error_code 只有一个类型
    assert exc_info.value.error_code == "1001"
    assert "超时" in exc_info.value.message
    assert exc_info.value.detail["tool"] == "probe.audit"


def test_side_effects_are_declared_explicitly() -> None:
    """§8.2.1：副作用类型必须显式登记，不能默认只读。"""
    registry, tools = build_mock_registry({})
    spec_by_name = {tool.spec.name: tool.spec for tool in tools}
    assert spec_by_name["probe.audit"].side_effects is ToolSideEffect.READ_ONLY
    assert spec_by_name["metric.run"].side_effects is ToolSideEffect.WRITE_RESULT


def test_tool_output_declares_evidence_source() -> None:
    """证据来源由工具自报（Probe 原始 / 指标结果），行动阶段不再靠工具名猜。"""
    from openkb_eval.agent_core.models import EvidenceSource

    registry, _ = build_mock_registry({"metrics": {"recall_cross_domain": {"score": 0.7}}})
    audit = registry.get("probe.audit").invoke({"scopes": ["changelog"]})
    metrics = registry.get("metric.run").invoke({"metric_id": "recall_cross_domain"})
    assert audit.evidence_source is EvidenceSource.PROBE_RAW
    assert metrics.evidence_source is EvidenceSource.METRIC_RESULT


def test_error_code_alias_names_share_the_same_numeric_code() -> None:
    """1002 的协议名称是 INVALID_ARGUMENT；INVALID_PARAMS 仅作同值兼容别名。"""
    from openkb_eval.agent_core.tool_result import ProbeErrorCode

    assert ProbeErrorCode.INVALID_ARGUMENT == 1002
    assert ProbeErrorCode.INVALID_PARAMS == ProbeErrorCode.INVALID_ARGUMENT


def test_unapproved_error_code_is_not_declared_in_constants() -> None:
    """2004 未获权威基线确认前，不得以正式常量形式存在于错误码表。"""
    from openkb_eval.agent_core.tool_result import ProbeErrorCode

    declared = {v for k, v in vars(ProbeErrorCode).items() if k.isupper()}
    assert 2004 not in declared


def test_unknown_error_code_falls_back_to_failed() -> None:
    """映射表未覆盖的错误码一律保守按 FAILED 处理，不猜测语义。"""
    from openkb_eval.evolve.stages.action import _ERROR_CODE_TO_STATUS

    assert _ERROR_CODE_TO_STATUS.get("2004") is None
