"""将指标管理 API 的已受理任务、结果详情对应到锁定的复测方案。"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from openkb_eval.agent_core.errors import ToolCallFailed
from openkb_eval.agent_core.models import MetricResultStatus, TriggerLevel
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.metric_ids import to_code
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
from openkb_eval.evolve.tools.handoff_metric import MetricServiceError
from openkb_eval.evolve.tools.metric_http import (
    _ACTIVE, _QA_METRICS, _TERMINAL, VerificationTransport, _MetricResultRef,
)
from openkb_eval.evolve.verification_metric import (
    VerificationMetricBatch, VerificationMetricResult, VerificationRequest, VerificationScope,
)


def _invalid(message: str) -> ProposalLifecycleError:
    return ProposalLifecycleError("VERIFICATION_METRIC_MISMATCH", message)


def _sampling(ref: str) -> dict[str, Any]:
    if ref == "all":
        return {"strategy": "all"}
    match = re.fullmatch(r"(first|random):count=([1-9][0-9]*):seed=(-?[0-9]+)", ref)
    if not match:
        raise ValueError("复测须绑定实际的采样策略、数量和随机种子")
    return {"strategy": match[1], "count": int(match[2]), "seed": int(match[3])}


class HttpVerificationMetric:
    """按确切的 QA 题库版本复测。基线版本由宿主从原批次档案获取。

    复测使用锁定的请求标识作为服务端幂等键。仅本机回放可读取合成诊断数值。
    """

    def __init__(
        self, transport: VerificationTransport, *, scope: VerificationScope, metric_ids: Sequence[str],
        level: TriggerLevel, baseline_version: Callable[[str, str], str],
        current_version: Callable[[], str], offline_replay: bool = False,
    ) -> None:
        if not metric_ids or len(set(metric_ids)) != len(metric_ids) or not set(metric_ids) <= _QA_METRICS:
            raise ValueError("复测需要已登记且不重复的 QA 指标")
        if scope.track not in {"PUBLIC", "PRIVATE"} or transport.timeout_s <= 0:
            raise ValueError("复测需要有效的题库轨道和请求期限")
        if type(offline_replay) is not bool or offline_replay and not transport.direct_loopback:
            raise ValueError("离线复测仅允许直接访问本机环回服务")
        self.transport = transport
        self.scope = scope
        self.metric_ids = tuple(sorted(metric_ids))
        self.level = level
        self.baseline_version = baseline_version
        self.current_version = current_version
        self.offline_replay = offline_replay
        self._datasets = {item.dataset_id: item.dataset_version for item in scope.datasets}
        self._sampling = _sampling(scope.sampling_ref)

    def _check_request(self, request: VerificationRequest) -> None:
        if (
            request.scope != self.scope or request.is_mock != self.offline_replay
            or not request.metric_versions or not request.metric_versions.keys() <= set(self.metric_ids)
            or self.current_version() != request.system_version
        ):
            raise _invalid("复测目标版本、题库、指标范围或来源与锁定方案不符")

    def submit_retest(self, request: VerificationRequest) -> str:
        self._check_request(request)
        if not request.cycle.starts_at <= utcnow() < request.cycle.ends_at:
            raise ProposalLifecycleError("VERIFICATION_CYCLE_NOT_ACTIVE", "复测派发已超出原窗口")
        body = {
            "adapter_id": self.scope.adapter_id, "dataset_ids": list(self._datasets),
            "dataset_versions": self._datasets, "trigger_level": self.level.value,
            "report_format": "markdown", "metric_ids": sorted(request.metric_versions),
            "sampling": self._sampling,
        }
        key = request.binding.request_id
        if self.offline_replay:
            body["diagnostic_id"] = key
        try:
            task_id = self.transport.create(body, key)
        except (MetricServiceError, ToolCallFailed) as exc:
            if isinstance(exc, MetricServiceError) and exc.http_status >= 500:
                raise ConnectionError from exc
            raise ProposalLifecycleError("METRIC_SUBMISSION_REJECTED", "指标服务拒绝或未确认复测请求") from exc
        if task_id in {request.source_task_id, key}:
            raise _invalid("复测任务须与基线及请求标识独立")
        return task_id

    def read_baseline(self, task_id: str, batch_id: str) -> VerificationMetricBatch | None:
        batch = self._read(task_id, self.baseline_version(task_id, batch_id))
        if batch and batch.batch_id != batch_id:
            raise _invalid("指定基线批次与远端批次不一致")
        return batch

    def lookup_retest(self, request: VerificationRequest) -> VerificationMetricBatch | None:
        self._check_request(request)
        # 受理回包丢失时，以同一键和完全相同的参数恢复服务端已登记的任务。
        task_id = request.task_id or self.submit_retest(request)
        if task_id == request.source_task_id:
            raise _invalid("复测不能复用基线任务")
        batch = self._read(task_id, request.system_version, request)
        self._check_request(request)
        return batch

    def _read(
        self, task_id: str, system_version: str, request: VerificationRequest | None = None,
    ) -> VerificationMetricBatch | None:
        if task_id in {".", ".."} or not task_id.strip():
            raise _invalid("任务标识无效")
        try:
            response = self.transport.detail(task_id)
            task = response["task"]
            if (
                task["id"] != task_id or task["tested_system"] != self.scope.target_id
                or task["adapter_id"] != self.scope.adapter_id
                or sorted(task["dataset_ids"]) != sorted(self._datasets)
                or task["trigger_level"] != self.level.value
            ):
                raise _invalid("任务与锁定的复测范围不一致")
            if task["status"] in _ACTIVE:
                return None
            if task["status"] not in _TERMINAL or not task.get("finished_at"):
                raise _invalid("任务终态或完成时间无效")
            metrics = []
            batches = set()
            for code in sorted(request.metric_versions) if request else self.metric_ids:
                matches = [item for item in response["metrics"] if to_code(item["metric_id"]) == code]
                if len(matches) != 1 or len(matches[0]["dataset_ids"]) != 1:
                    raise _invalid("每个复测指标须唯一绑定一个题库分项")
                item = matches[0]
                dataset_id = item["dataset_ids"][0]
                if dataset_id not in self._datasets or item["metric_run_id"] != f"{code}:{dataset_id}":
                    raise _invalid("任务分项与题库不一致")
                query = {
                    "tested_system": self.scope.target_id, "task_id": task_id,
                    "adapter_id": self.scope.adapter_id, "dataset_id": dataset_id,
                }
                row = self.transport.result(code, query)
                ref = _MetricResultRef.from_result(row)
                if ref.query != query or ref.metric_id != code or ref.dataset_version != self._datasets[dataset_id]:
                    raise _invalid("复测结果与任务分项或版本不一致")
                metrics.append(self._result(row, ref, task["status"], request))
                batches.add(ref.batch_id)
            if len(batches) != 1:
                raise _invalid("复测指标属于不同的批次")
            return VerificationMetricBatch(
                task_id=task_id, batch_id=batches.pop(), scope=self.scope,
                measured_at=task["finished_at"], metrics=tuple(metrics), system_version=system_version,
                is_mock=self.offline_replay, retest=request.binding if request else None,
            )
        except MetricServiceError as exc:
            if exc.http_status >= 500:
                raise ConnectionError from exc
            raise ProposalLifecycleError("METRIC_QUERY_FAILED", "指标服务拒绝任务或结果回查") from exc
        except (KeyError, TypeError, ToolCallFailed) as exc:
            raise _invalid("指标服务的任务或结果格式无效") from exc

    def _result(
        self, row: dict[str, Any], ref: _MetricResultRef, task_status: str,
        request: VerificationRequest | None,
    ) -> VerificationMetricResult:
        provenance = row["provenance"]
        versions = (provenance.get("registry_version"), provenance.get("scoring_version"))
        sampled = row["datasets"][0]
        if (
            not all(isinstance(v, str) and v.strip() for v in versions)
            or row["track"] != self.scope.track or provenance.get("trigger_level") != self.level.value
            or sampled["sampling_strategy"] != self.scope.sampling_ref
            or sampled["selected_count"] != row["coverage"]["selected_count"]
            or self._sampling.get("count", sampled["selected_count"]) != sampled["selected_count"]
        ):
            raise _invalid("指标口径、轨道或采样与复测约束不一致")
        if request and self.offline_replay and row["diagnostic_id"] != request.binding.request_id:
            raise _invalid("回放结果未绑定原复测请求")
        if provenance.get("system_version") and request and provenance["system_version"] != request.system_version:
            raise _invalid("复测回包的系统版本不符")
        value = row["value"]
        reason = row["reason"]
        valid = row["sample"]["valid_count"]
        state = MetricResultStatus.MEASURABLE
        if row["status"] in {"na", "failed"}:
            state = MetricResultStatus.N_A if row["status"] == "na" else MetricResultStatus.FAILED
        elif task_status != "completed" or not row["coverage"]["complete"] or not valid or value is None:
            state, reason = MetricResultStatus.UNCERTAIN, "批次或有效样本不完整"
        elif not self.offline_replay and (
            # 诊断关联的结果不能作为正式复测依据：record_kind 可能仍为 formal，
            # 但 diagnostic_id 表明它服务于某次诊断任务。
            row.get("diagnostic_id") is not None
            or row["record_kind"] != "formal" or row["qualification"]["reportable"] is not True
            or str(provenance.get("material_origin", "")).startswith("synthetic")
        ):
            state, reason = MetricResultStatus.UNCERTAIN, "诊断或合成结果不能作为正式验证依据"
        interval = row["confidence_interval"] or {}
        return VerificationMetricResult(
            metric_id=ref.metric_id, metric_version=":".join(versions), unit=row["unit"],
            status=state, value=value, sample_size=valid, result_ref=ref.locator, reason=reason or None,
            dataset_id=ref.dataset_id, ci_lower=interval.get("lower"), ci_upper=interval.get("upper"),
        )
