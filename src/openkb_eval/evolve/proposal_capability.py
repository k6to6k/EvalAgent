"""Pre-signature and pre-execution capability checks for formal proposals.

The check is intentionally about the deployed executor registry, not about a
proposal's label.  A ``retrieval_config`` proposal is not routed to the metric
target-line executor merely because both use a dict payload.  When no
executor is bound to the proposal's controlled target, signing is refused with
an actionable reason before any signature is recorded.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from openkb_eval.agent_core.models import change_component
from openkb_eval.evolve.proposal_lifecycle import ImplementationRequest
from openkb_eval.evolve.proposal_store import ProposalSubmission


def assess_proposal_capability(
    router: Any, source: ProposalSubmission, *, validate_change: bool = False,
) -> dict[str, Any]:
    proposal = source.proposal
    proposal_type = proposal.proposal_type.value
    component = change_component(proposal.proposal_type)
    executors = getattr(router, "_executors", {})
    executor = executors.get(component)
    reasons: list[str] = []
    codes: list[str] = []

    def reject(code: str, message: str) -> None:
        if code not in codes:
            codes.append(code)
        reasons.append(f"{code}: {message}")

    if source.is_mock or proposal_type == "mock":
        reject("MOCK_NOT_EXECUTABLE", "正式部署只执行真实变更，不接受 mock 提案")
    if component is None:
        reject("PROPOSAL_TYPE_UNSUPPORTED", f"未知提案类型 {proposal_type}")
    elif executor is None:
        reject(
            "EXECUTOR_NOT_REGISTERED",
            f"{proposal_type} 经协议归一化为组件 {component}，当前部署未注册该组件的受控执行器",
        )
    if proposal_type == "retrieval_config" and executor is not None:
        # A has a real RetrievalConfigExecutor writing the JSON read by
        # openkb_llama/store.py.  The old B blanket rejection is obsolete, but
        # only the audited contract is accepted: no candidate_depth and no
        # silent renaming to metric top_k.
        bound_target = getattr(executor, "target_id", None)
        expected_component = f"{bound_target}.retrieval" if bound_target else None
        if proposal.target_component != expected_component:
            reject(
                "TARGET_COMPONENT_MISMATCH",
                f"提案 target_component={proposal.target_component}，检索执行器受控对象为 {expected_component}",
            )
        missing_rollback = [
            name for name in ("execute_rollback", "lookup_rollback", "lookup_implementation", "current_version")
            if not callable(getattr(executor, name, None))
        ]
        if missing_rollback:
            reject("ROLLBACK_CAPABILITY_MISSING", "执行器缺少 " + ", ".join(missing_rollback))
        journal = Path(str(getattr(executor, "_journal_path", "")) + ".operations.sqlite3")
        if not journal.parent.is_dir():
            reject("ROLLBACK_SNAPSHOT_STORAGE_UNAVAILABLE", "执行器操作库目录不存在，无法保存恢复快照")
        changed_keys = set(proposal.change_content.before) | set(proposal.change_content.after)
        if "candidate_depth" in changed_keys:
            reject(
                "RETRIEVAL_CANDIDATE_DEPTH_UNSUPPORTED",
                "candidate_depth 是旧候选实验参数字段，不在 A RetrievalConfigExecutor 契约内；"
                "不能自动等同 top_k/retrieve_top_k 或请求 k",
            )
    if executor is not None:
        bound_target = getattr(executor, "target_id", None)
        if bound_target and source.target_id != bound_target:
            reject("TARGET_SYSTEM_MISMATCH", f"提案 target_id={source.target_id}，执行器绑定 {bound_target}")
        if component == "judge":
            expected_component = f"{bound_target}.judge"
            if proposal_type != "prompt_config":
                reject("PROPOSAL_TYPE_TARGET_MISMATCH", "judge 执行器只接受 prompt_config 裁判重校准提案")
            if proposal.target_component != expected_component:
                reject(
                    "TARGET_COMPONENT_MISMATCH",
                    f"提案 target_component={proposal.target_component}，裁判执行器受控对象为 {expected_component}",
                )
            missing_rollback = [
                name for name in ("execute_rollback", "lookup_rollback", "lookup_implementation", "current_version")
                if not callable(getattr(executor, name, None))
            ]
            if missing_rollback:
                reject("ROLLBACK_CAPABILITY_MISSING", "执行器缺少 " + ", ".join(missing_rollback))
            journal = Path(str(getattr(executor, "_journal_path", "")) + ".operations.sqlite3")
            if not journal.parent.is_dir():
                reject("ROLLBACK_SNAPSHOT_STORAGE_UNAVAILABLE", "执行器操作库目录不存在，无法保存恢复快照")
            if validate_change and not reasons:
                try:
                    from openkb_eval.judge.calibration import calibration_from_dict
                    before = proposal.change_content.before
                    after = proposal.change_content.after
                    calibration_from_dict(before)
                    calibration_from_dict(after)
                    request = ImplementationRequest(
                        proposal_ref="capability-preflight", request_id="capability-preflight",
                        executor_id="executor", target_id=source.target_id,
                        target_component=component, is_mock=source.is_mock,
                    )
                    executor.validate_change(request, source)
                except Exception as exc:
                    reject("PARAMETER_OR_VERSION_UNSUPPORTED", f"变更参数/目标当前版本校验失败：{type(exc).__name__}: {exc}")
        elif validate_change and not reasons:
            try:
                request = ImplementationRequest(
                    proposal_ref="capability-preflight", request_id="capability-preflight",
                    executor_id="executor", target_id=source.target_id,
                    target_component=component, is_mock=source.is_mock,
                )
                executor.validate_change(request, source)
            except Exception as exc:
                reject("PARAMETER_OR_VERSION_UNSUPPORTED", f"执行器校验失败：{type(exc).__name__}: {exc}")
    # Merge the target-capability model (T3).  It is the same source used by
    # GET /api/v1/target-capabilities and by A's pre-generation filtering, so
    # historical 0005/0007/0009/0012-style top_k/strategy proposals are
    # rejected with the concrete semantic/protocol reason instead of merely
    # "executor missing".  No approval rule or threshold is changed here.
    from openkb_eval.evolve.target_capability import assess_target_capability

    target_capability = assess_target_capability(
        router, source, validate_change=validate_change,
        authorized_targets=getattr(router, "authorized_targets", None),
    )
    for block in target_capability.get("blocks", []):
        code = str(block.get("code") or "")
        if not code:
            continue
        extra = ""
        if block.get("fields"):
            extra = "（字段：" + "、".join(str(x) for x in block["fields"]) + "）"
        reject(code, str(block.get("message") or code) + extra)
    return {
        "supported": not reasons,
        "codes": codes,
        "reasons": reasons,
        "proposal_type": proposal_type,
        "change_component": component,
        "target_component": proposal.target_component,
        "registered_components": sorted(str(key) for key in executors),
        "validated_current_target": bool(validate_change and not reasons),
        "checked_scope": "当前部署的真实执行器注册表；仅表示具备执行与回滚能力，不表示效果收益成立",
        "target_capability": {
            "schema_version": target_capability.get("schema_version"),
            "semantic_object": target_capability.get("semantic_object"),
            "semantic_layer": target_capability.get("semantic_layer"),
            "knowledge_base_ability_impact": target_capability.get("knowledge_base_ability_impact"),
            "executor_registered": target_capability.get("executor_registered"),
            "authorized_declared": target_capability.get("authorized_declared"),
            "readable": target_capability.get("readable"),
            "writable": target_capability.get("writable"),
            "effect_verifiable": target_capability.get("effect_verifiable"),
            "rollback_recoverable": target_capability.get("rollback_recoverable"),
            "blocks": target_capability.get("blocks", []),
            "warnings": target_capability.get("warnings", []),
            "field_checks": target_capability.get("field_checks", []),
            "evidence_sources": target_capability.get("evidence_sources", []),
        },
    }


__all__ = ["assess_proposal_capability"]
