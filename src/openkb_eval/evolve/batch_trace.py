"""Keep report, diagnostic-action and proposal-retest identities in separate namespaces."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from openkb_eval.agent_core.models import ActionBatchLink, OriginalReportBatch

if TYPE_CHECKING:
    from openkb_eval.agent_core.models import AgentRunLog
    from openkb_eval.evolve.proposal_store import ProposalRecord


def identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and value and value.strip() == value else None


def evidence_refs(values: Any) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(ref for item in values if (ref := identifier(item)) is not None))


def diagnostic_id(run_id: str, round_number: int) -> str:
    return f"{run_id}-r{round_number}"


def parse_action_batch(
    payload: Mapping[str, Any], *, run_id: str, round_number: int, step_id: int,
    original: OriginalReportBatch | None, evidence_id: str | None, is_mock: bool,
) -> ActionBatchLink | None:
    expected = diagnostic_id(run_id, round_number)
    batch, task = identifier(payload.get("batch_id")), identifier(payload.get("task_id"))
    if payload.get("diagnostic_id") != expected or not batch or not task:
        return None
    if len({batch, task, expected, run_id}) != 4 or (original and batch == original.batch_id):
        return None
    return ActionBatchLink(
        round=round_number, step_id=step_id, diagnostic_id=expected, task_id=task, batch_id=batch,
        evidence_ids=(evidence_id,) if evidence_id else (),
        evidence_refs=evidence_refs(payload.get("evidence_refs")) if evidence_id else (),
        is_mock=is_mock,
    )


def original_from_report(
    detail: Mapping[str, Any], *, accepted_refs: Sequence[str],
) -> OriginalReportBatch:
    """Use the existing R5 detail response. Reject ambiguous/missing originals.

    The report adapter supplies only references it validated against that detail's `evidence`.
    The wire shape of individual evidence objects is not assumed here.
    """
    phenomenon = detail.get("phenomenon")
    if detail.get("type") != "R5" or not isinstance(phenomenon, list) or not any(
        identifier(item) for item in phenomenon
    ):
        raise ValueError("只接受包含异常现象的 R5 详情")
    batches = detail.get("source_batch_ids")
    tasks = detail.get("source_task_ids", [])
    if not isinstance(batches, list) or len(batches) != 1 or not (batch := identifier(batches[0])):
        raise ValueError("报告详情必须定位到一个原异常批次")
    if not isinstance(tasks, list) or len(tasks) > 1 or (tasks and not identifier(tasks[0])):
        raise ValueError("报告详情的原异常任务与批次无法配对")
    return OriginalReportBatch(batch_id=batch, task_id=tasks[0] if tasks else None,
                               evidence_refs=evidence_refs(accepted_refs))


def original_from_task(
    detail: Mapping[str, Any], *, accepted_refs: Sequence[str],
) -> OriginalReportBatch:
    task = detail.get("task")
    if not isinstance(task, Mapping) or not (batch := identifier(task.get("batch_id"))):
        raise ValueError("任务详情缺少原异常批次")
    if task.get("status") not in ("completed", "partial", "failed", "no_results"):
        raise ValueError("原评测任务尚未结束或状态未知")
    if not (task_id := identifier(task.get("id"))):
        raise ValueError("任务详情缺少任务号")
    return OriginalReportBatch(batch_id=batch, task_id=task_id, evidence_refs=evidence_refs(accepted_refs))


def resolve_original_batch(
    get_detail: Callable[[str], Mapping[str, Any]], *,
    select_evidence: Callable[[Mapping[str, Any], str], Sequence[str]],
    report_id: str | None = None, task_id: str | None = None,
) -> OriginalReportBatch:
    """Use the confirmed read endpoints via the caller's authenticated report client."""
    if (report_id is None) == (task_id is None):
        raise ValueError("须指定一个原异常报告号或原评测任务号")
    source = report_id if report_id is not None else task_id
    if not (key := identifier(source)):
        raise ValueError("报告号或任务号无效")
    resource = "reports" if report_id is not None else "tasks"
    detail = get_detail(f"/api/v1/{resource}/{quote(key, safe='')}/detail")
    if not isinstance(detail, Mapping):
        raise ValueError("原异常详情缺失")
    parse = original_from_report if report_id is not None else original_from_task
    original = parse(detail, accepted_refs=())
    if report_id is not None and detail.get("id") != report_id:
        raise ValueError("R5 详情与请求的报告编号不一致")
    if task_id is not None and original.task_id != task_id:
        raise ValueError("任务详情与请求的原评测任务不一致")
    return original.model_copy(update={"evidence_refs": evidence_refs(select_evidence(detail, original.batch_id))})


def bind_r5_material(
    material: Mapping[str, Any], original: OriginalReportBatch, *, references: Sequence[str],
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Bind the existing report material to its original only; never invent a wire schema.

    Filter known evidence reference fields without rewriting other material fields.
    Ancillary action/retest links stay in Agent/lifecycle logs.
    """
    if not identifier(original.batch_id):
        raise ValueError("R5 缺少已核验的原异常批次")
    record = dict(material)
    for key, value in (("batch_id", original.batch_id), ("task_id", original.task_id)):
        if record.get(key) is not None and record[key] != value:
            raise ValueError("报告材料不能替换原异常批次或任务号")
        if value is not None:
            record[key] = value
        else:
            record.pop(key, None)
    allowed = set(original.evidence_refs)

    def project(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: [ref for ref in evidence_refs(item) if ref in allowed]
                    if key in ("evidence_refs", "evidence_ids") else project(item)
                    for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [project(item) for item in value]
        return value

    projected = project(record)
    if "root_causes" in projected:
        causes = projected["root_causes"]
        if not isinstance(causes, list):
            raise ValueError("R5 的 root_causes 必须为数组")
        for cause in causes:
            if not isinstance(cause, dict):
                raise ValueError("R5 根因必须为对象")
            items = cause.get("evidence")
            if not isinstance(items, list):
                raise ValueError("R5 根因必须引用原异常批次证据")
            accepted = list(dict.fromkeys(
                ref for item in items if isinstance(item, dict) and item.get("kind") == "evidence"
                and (ref := identifier(item.get("id"))) is not None and ref in allowed
            ))
            if not accepted:
                # Do not turn an unsubstantiated conclusion into an apparently valid payload.
                raise ValueError("R5 根因没有原异常批次认可的证据")
            cause["evidence"] = [{"kind": "evidence", "id": ref} for ref in accepted]
    return projected, tuple(ref for ref in evidence_refs(references) if ref in allowed)


def trace_retests(log: AgentRunLog, proposal: ProposalRecord) -> list[dict[str, Any]]:
    """Read existing verification observations; never infer a retest from Action output."""
    if proposal.submission.run_id != log.run_id:
        raise ValueError("复测提案不属于该智能体循环")
    excluded = {link.batch_id for link in log.action_batches}
    if log.original_batch is not None:
        excluded.add(log.original_batch.batch_id)
    results = []
    for event in proposal.later_events:
        detail = event.detail
        if event.event_type != "VERIFICATION" or not detail or detail.get("phase") != "OBSERVATION":
            continue
        batch = detail.get("batch")
        if not isinstance(batch, dict) or (issues := detail.get("issues")) != []:
            continue
        binding = batch.get("retest")
        if not isinstance(binding, dict) or (
            binding.get("proposal_ref"), binding.get("cycle_id"), binding.get("request_id"),
        ) != (proposal.proposal_ref, detail.get("cycle_id"), detail.get("request_id")):
            continue
        batch_id, task_id = identifier(batch.get("batch_id")), identifier(batch.get("task_id"))
        if not batch_id or not task_id or batch_id == task_id or batch_id in excluded:
            continue
        excluded.add(batch_id)
        metrics = batch.get("metrics") or []
        results.append({
            "batch_id": batch_id, "task_id": task_id, "cycle_id": binding["cycle_id"],
            "request_id": binding["request_id"], "proposal_ref": proposal.proposal_ref,
            "agent_run_id": log.run_id, "origin_round": proposal.submission.round,
            "result_refs": evidence_refs([row.get("result_ref") for row in metrics if isinstance(row, dict)]),
            "is_mock": batch.get("is_mock"),
        })
    return results
