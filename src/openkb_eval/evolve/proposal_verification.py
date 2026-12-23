"""按锁定方案委托 Metric 复测并记录收益判定。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from pydantic import ValidationError

from openkb_eval.agent_core.models import MetricResultStatus, ProposalStatus, RollbackStatus
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.guardrail import evaluate_benefit_falsification
from openkb_eval.evolve.proposal_lifecycle import (
    ImplementationReceipt, ProposalLifecycleError, _applied_implementation, _identifier, _new_event,
)
from openkb_eval.evolve.proposal_store import (
    ProposalEventResult, ProposalLifecycleEvent, ProposalRecord, ProposalSubmission, SqliteProposalStore,
)
from openkb_eval.evolve.verification_metric import (
    EvolutionSettings, GainThreshold, RetestBinding, VerificationCycle, VerificationGainPolicy, VerificationMetricBatch,
    VerificationPlan, VerificationRequest,
)


_PLAN_STATES = {ProposalStatus.PENDING, ProposalStatus.APPROVED, ProposalStatus.APPLIED}
_VERDICTS = {ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED}


def _events(
    record: ProposalRecord, phase: str, cycle_id: str | None = None
) -> tuple[ProposalLifecycleEvent, ...]:
    return tuple(
        event for event in record.later_events
        if event.event_type == "VERIFICATION" and event.detail is not None
        and event.detail.get("phase") == phase
        and (cycle_id is None or event.detail.get("cycle_id") == cycle_id)
    )


def _plan(record: ProposalRecord) -> tuple[ProposalLifecycleEvent, VerificationPlan]:
    events = _events(record, "PLAN")
    if not events:
        raise ProposalLifecycleError("VERIFICATION_PLAN_REQUIRED", "需要锁定有权威基线的验证方案")
    event = events[0]
    return event, VerificationPlan.model_validate(event.detail["plan"])


def _cycles(record: ProposalRecord) -> tuple[VerificationCycle, ...]:
    started = _events(record, "START")
    return tuple(VerificationCycle.model_validate(c) for c in started[0].detail["cycles"]) if started else ()


def _cycle(record: ProposalRecord, cycle_id: str) -> VerificationCycle:
    cycle = next((cycle for cycle in _cycles(record) if cycle.cycle_id == cycle_id), None)
    if cycle is None:
        raise ProposalLifecycleError("VERIFICATION_CYCLE_UNKNOWN", "找不到已锁定的评测周期")
    return cycle


def _task_id(record: ProposalRecord, cycle_id: str) -> str | None:
    for event in record.later_events:
        if event.event_type != "VERIFICATION" or event.detail is None:
            continue
        detail = event.detail
        if detail.get("cycle_id") != cycle_id:
            continue
        if detail.get("phase") == "TASK":
            return detail["task_id"]
        if detail.get("phase") == "OBSERVATION" and detail.get("batch") is not None:
            return detail["batch"]["task_id"]
    return None


def _request(record: ProposalRecord, cycle_id: str) -> VerificationRequest:
    requests = _events(record, "REQUEST", cycle_id)
    if not requests:
        raise ProposalLifecycleError("VERIFICATION_REQUEST_NOT_FOUND", "本周期没有已登记的复测请求")
    _, plan = _plan(record)
    detail = requests[0].detail
    if "rollback_ref" in detail:
        cycle = VerificationCycle.model_validate(detail["cycle"])
        system_version = detail["system_version"]
    else:
        _, receipt = _applied_implementation(record)
        cycle = _cycle(record, cycle_id)
        system_version = receipt.after_version
    baseline = plan.baseline
    by_metric = baseline.by_metric
    return VerificationRequest(
        binding=RetestBinding(
            proposal_ref=record.proposal_ref, cycle_id=cycle_id, request_id=detail["request_id"],
        ),
        cycle=cycle, requested_at=requests[0].occurred_at,
        scope=baseline.scope, system_version=system_version,
        source_task_id=baseline.task_id, source_batch_id=baseline.batch_id,
        metric_versions={metric_id: by_metric[metric_id].metric_version for metric_id in plan.metric_ids},
        is_mock=record.submission.is_mock, task_id=_task_id(record, cycle_id),
    )


def _metric_batch(value: VerificationMetricBatch) -> VerificationMetricBatch:
    """只接收可信查询方映射的权威结果，保留交接样例的 observation 边界。"""
    if not isinstance(value, VerificationMetricBatch):
        raise ProposalLifecycleError("METRIC_RESULT_INVALID", "需要由 Metric 提供的已发布批次")
    try:
        return VerificationMetricBatch.model_validate(value)
    except ValidationError as exc:
        raise ProposalLifecycleError("METRIC_RESULT_INVALID", "Metric 批次字段不完整或不合法") from exc


def _placeholder(result_ref: str | None) -> bool:
    return result_ref is not None and result_ref.lower().startswith(("mock://", "placeholder://"))


def _check_baseline(plan: VerificationPlan, receipt: ImplementationReceipt) -> None:
    if (
        plan.baseline.system_version != receipt.before_version
        or plan.baseline.measured_at >= receipt.effective_at
    ):
        raise ProposalLifecycleError("VERIFICATION_BASELINE_MISMATCH", "基线须来自变更前版本且早于生效时间")


def _observation_issues(
    batch: VerificationMetricBatch, request: VerificationRequest, plan: VerificationPlan
) -> list[str]:
    issues: list[str] = []
    if batch.scope != request.scope:
        issues.append("EVALUATION_SCOPE_MISMATCH")
    if batch.system_version != request.system_version:
        issues.append("SYSTEM_VERSION_MISMATCH")
    if (
        not request.cycle.starts_at <= batch.measured_at < request.cycle.ends_at
        or batch.measured_at < request.requested_at
        or batch.measured_at > utcnow()
    ):
        issues.append("MEASUREMENT_OUTSIDE_CYCLE")
    baseline_metrics = plan.baseline.by_metric
    observed_metrics = batch.by_metric
    for metric_id in plan.metric_ids:
        before, after = baseline_metrics[metric_id], observed_metrics.get(metric_id)
        if after is None:
            issues.append(f"{metric_id}:RESULT_MISSING")
            continue
        if (after.metric_version, after.unit, after.dataset_id) != (
            before.metric_version, before.unit, before.dataset_id,
        ):
            issues.append(f"{metric_id}:METRIC_DEFINITION_MISMATCH")
        if after.status is not MetricResultStatus.MEASURABLE:
            issues.append(f"{metric_id}:{after.status.value}")
        if not request.is_mock and _placeholder(after.result_ref):
            issues.append(f"{metric_id}:UNVERIFIED_RESULT_REF")
    return issues


def _is_comparable(event: ProposalLifecycleEvent) -> bool:
    return event.detail["batch"] is not None and not event.detail["issues"]


def _require_change_for_verification(record: ProposalRecord) -> None:
    if record.rollback_status in (RollbackStatus.IN_PROGRESS, RollbackStatus.SUCCEEDED):
        raise ProposalLifecycleError("CHANGE_ROLLBACK_STARTED", "撤销已发起，原变更验证不能继续推进")


def _closed_observations(record: ProposalRecord) -> list[ProposalLifecycleEvent]:
    if record.status is not ProposalStatus.VERIFYING:
        raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "只有验证中的提案可作最终判定")
    _require_change_for_verification(record)
    cycles = _cycles(record)
    if not cycles or utcnow() < cycles[-1].ends_at:
        raise ProposalLifecycleError("VERIFICATION_WINDOW_OPEN", "评测观察周期尚未结束")
    observations: list[ProposalLifecycleEvent] = []
    for cycle in cycles:
        observed = _events(record, "OBSERVATION", cycle.cycle_id)
        if not observed or not _is_comparable(observed[-1]):
            raise ProposalLifecycleError("VERIFICATION_EVIDENCE_INCOMPLETE", "缺少评测周期的可比结果")
        observations.append(observed[-1])
    return observations


def _verdict_detail(
    record: ProposalRecord, reason: str, observations: list[ProposalLifecycleEvent],
) -> dict[str, object]:
    plan_event, _ = _plan(record)
    implementation_event, _ = _applied_implementation(record)
    return {
        "phase": "VERDICT", "reason": reason, "plan_ref": plan_event.event_ref,
        "implementation_ref": implementation_event.event_ref,
        "observation_refs": [event.event_ref for event in observations],
    }


class ProposalVerificationService:
    """使用可信授权及 Metric 回调推进已生效提案的验证。

    Metric 回调在写事务外执行，负责实际计算与正式存储。这里存交接标识、结果引用及摘要。
    """

    def __init__(
        self,
        store: SqliteProposalStore,
        *,
        authorize_verification: Callable[[str, ProposalSubmission], bool] | None = None,
        authorize_judgment: Callable[[str, ProposalSubmission], bool] | None = None,
        read_baseline: Callable[[str, str], VerificationMetricBatch | None] | None = None,
        submit_retest: Callable[[VerificationRequest], str | None] | None = None,
        lookup_retest: Callable[[VerificationRequest], VerificationMetricBatch | None] | None = None,
        before_submit: Callable[[VerificationRequest], None] | None = None,
    ) -> None:
        self.store = store
        self._authorize_verification = authorize_verification
        self._authorize_judgment = authorize_judgment
        self._read_baseline = read_baseline
        self._submit_retest = submit_retest
        self._lookup_retest = lookup_retest
        self._before_submit = before_submit

    def _record(self, proposal_ref: str) -> ProposalRecord:
        record = self.store.get(proposal_ref)
        if record is None:
            raise ProposalLifecycleError("PROPOSAL_NOT_FOUND", "找不到指定提案")
        return record

    def _append(
        self, proposal_ref: str, decide: Callable[[ProposalRecord], ProposalLifecycleEvent]
    ) -> ProposalEventResult:
        result = self.store._append_lifecycle_event(proposal_ref, decide)
        if result is None:
            raise ProposalLifecycleError("PROPOSAL_NOT_FOUND", "找不到指定提案")
        return result

    def _authorize(self, actor_id: str, record: ProposalRecord, *, judgment: bool = False) -> None:
        _identifier(actor_id)
        checker = self._authorize_judgment if judgment else self._authorize_verification
        if (
            checker is None or checker(actor_id, record.submission) is not True
            or judgment and actor_id == record.submission.proposal.proposer
        ):
            raise ProposalLifecycleError("VERIFICATION_FORBIDDEN", "当前身份没有此提案的操作权限")

    def freeze_plan(
        self, proposal_ref: str, *, actor_id: str, baseline_task_id: str, baseline_batch_id: str,
        metric_ids: Sequence[str], gain_policy: VerificationGainPolicy | None = None,
    ) -> ProposalEventResult:
        """授权评审人指定基线和指标。评测条件及计算版本从权威基线锁定。"""
        _identifier(baseline_task_id)
        _identifier(baseline_batch_id)
        if isinstance(metric_ids, (str, bytes)):
            raise ProposalLifecycleError("VERIFICATION_PLAN_INVALID", "需要提供指标标识列表")
        selected = tuple(sorted(_identifier(value) for value in metric_ids))
        if not selected or len(set(selected)) != len(selected):
            raise ProposalLifecycleError("VERIFICATION_PLAN_INVALID", "需要至少一个且不重复的指标")
        if gain_policy is not None:
            try:
                gain_policy = VerificationGainPolicy.model_validate(gain_policy)
            except ValidationError as exc:
                raise ProposalLifecycleError("VERIFICATION_GAIN_POLICY_INVALID", "收益策略配置无效") from exc
        record = self._record(proposal_ref)
        self._authorize(actor_id, record, judgment=True)
        if _events(record, "PLAN"):
            event, plan = _plan(record)
            if (plan.baseline.task_id, plan.baseline.batch_id, plan.metric_ids, plan.gain_policy) != (
                baseline_task_id, baseline_batch_id, selected, gain_policy,
            ):
                raise ProposalLifecycleError("VERIFICATION_PLAN_CONFLICT", "本提案已有不同的锁定方案")
            return ProposalEventResult(record, event, created=False)
        if record.status not in _PLAN_STATES:
            raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "当前状态无法锁定验证方案")
        if self._read_baseline is None:
            raise ProposalLifecycleError("METRIC_BASELINE_UNAVAILABLE", "需要配置权威基线查询")
        try:
            source = self._read_baseline(baseline_task_id, baseline_batch_id)
        except (TimeoutError, ConnectionError) as exc:
            raise ProposalLifecycleError("METRIC_BASELINE_UNAVAILABLE", "暂时无法回读基线") from exc
        except ValidationError as exc:
            raise ProposalLifecycleError("METRIC_RESULT_INVALID", "基线批次字段不完整或不合法") from exc
        if source is None:
            raise ProposalLifecycleError("METRIC_BASELINE_UNAVAILABLE", "基线批次尚未发布或不存在")
        baseline = _metric_batch(source)
        if (
            (baseline.task_id, baseline.batch_id) != (baseline_task_id, baseline_batch_id)
            or baseline.scope.target_id != record.submission.target_id
            or baseline.is_mock != record.submission.is_mock or baseline.measured_at > utcnow()
        ):
            raise ProposalLifecycleError("VERIFICATION_BASELINE_MISMATCH", "基线与指定来源、目标或时间不一致")
        by_metric = baseline.by_metric
        for metric_id in selected:
            metric = by_metric.get(metric_id)
            if (
                metric is None or metric.status is not MetricResultStatus.MEASURABLE
                or not baseline.is_mock and _placeholder(metric.result_ref)
            ):
                raise ProposalLifecycleError("METRIC_BASELINE_UNUSABLE", "基线缺少指定指标的有效结果")
        baseline = baseline.model_copy(update={"metrics": tuple(by_metric[key] for key in selected)})
        try:
            plan = VerificationPlan(baseline=baseline, metric_ids=selected, gain_policy=gain_policy)
        except ValidationError as exc:
            raise ProposalLifecycleError("VERIFICATION_GAIN_POLICY_INVALID", "收益阈值须对应复测指标") from exc
        detail = {
            "phase": "PLAN",
            "plan": plan.model_dump(mode="json", exclude={"gain_policy"} if gain_policy is None else None),
        }

        def decide(current: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(actor_id, current, judgment=True)
            previous = _events(current, "PLAN")
            if previous:
                if previous[0].detail == detail:
                    return previous[0]
                raise ProposalLifecycleError("VERIFICATION_PLAN_CONFLICT", "本提案已有不同的锁定方案")
            if current.status not in _PLAN_STATES:
                raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "当前状态无法锁定验证方案")
            if current.status is ProposalStatus.APPLIED:
                _check_baseline(plan, _applied_implementation(current)[1])
            return _new_event(current, "VERIFICATION", actor_id, current.status, detail)

        return self._append(proposal_ref, decide)

    def freeze_from_settings(
        self, proposal_ref: str, *, actor_id: str, baseline_task_id: str, baseline_batch_id: str,
        settings: EvolutionSettings, thresholds: Sequence[GainThreshold],
    ) -> ProposalEventResult:
        """以授权人给出的结构化阈值及统一运行配置锁定策略。"""
        try:
            policy = VerificationGainPolicy.from_settings(settings, tuple(thresholds))
        except (ValidationError, AttributeError) as exc:
            raise ProposalLifecycleError("VERIFICATION_GAIN_POLICY_INVALID", "收益策略配置无效") from exc
        return self.freeze_plan(
            proposal_ref, actor_id=actor_id, baseline_task_id=baseline_task_id,
            baseline_batch_id=baseline_batch_id, metric_ids=[t.metric_id for t in policy.thresholds],
            gain_policy=policy,
        )

    def advance_cycles(self, proposal_ref: str, *, actor_id: str, period: timedelta) -> bool:
        """按已落库窗口推进一次，到达最终判定时间时返回 True。"""
        record = self._record(proposal_ref)
        self._authorize(actor_id, record)
        _, plan = _plan(record)
        if plan.gain_policy is None or period <= timedelta():
            raise ProposalLifecycleError("VERIFICATION_GAIN_POLICY_REQUIRED", "缺少收益策略或有效周期长度")
        _require_change_for_verification(record)
        cycles = _cycles(record)
        if not cycles:
            now = utcnow()
            windows = [
                VerificationCycle(
                    cycle_id=f"observation-{i + 1}", starts_at=now + period * i, ends_at=now + period * (i + 1),
                )
                for i in range(plan.gain_policy.observation_periods)
            ]
            try:
                record = self.start_verification(proposal_ref, actor_id=actor_id, cycles=windows).record
            except ProposalLifecycleError as exc:
                if exc.error_code != "VERIFICATION_CYCLE_CONFLICT":
                    raise
                # 另一调度实例已提交窗口。沿用先落库的时间，不能以本机当前时间重置。
                record = self._record(proposal_ref)
                if not _cycles(record):
                    raise
            cycles = _cycles(record)
        for cycle in cycles:
            now = utcnow()
            if cycle.starts_at > now:
                return False
            observed = _events(record, "OBSERVATION", cycle.cycle_id)
            if observed and _is_comparable(observed[-1]):
                continue
            if not _events(record, "REQUEST", cycle.cycle_id):
                if now >= cycle.ends_at:
                    raise ProposalLifecycleError("VERIFICATION_CYCLE_MISSED", "该周期结束前没有派发复测")
                self.request_retest(proposal_ref, actor_id=actor_id, cycle_id=cycle.cycle_id)
            observed_result = self.refresh_retest(proposal_ref, actor_id=actor_id, cycle_id=cycle.cycle_id)
            record = observed_result.record
        return utcnow() >= cycles[-1].ends_at and all(
            (observed := _events(record, "OBSERVATION", cycle.cycle_id)) and _is_comparable(observed[-1])
            for cycle in cycles
        )

    def start_verification(
        self, proposal_ref: str, *, actor_id: str, cycles: Sequence[VerificationCycle]
    ) -> ProposalEventResult:
        """按锁定方案登记实际周期窗口，已生效提案进入 VERIFYING。"""
        try:
            ordered = sorted((VerificationCycle.model_validate(cycle) for cycle in cycles),
                             key=lambda cycle: cycle.starts_at)
        except ValidationError as exc:
            raise ProposalLifecycleError("VERIFICATION_CYCLE_INVALID", "评测周期格式无效") from exc
        if (
            len(ordered) < 2 or len({cycle.cycle_id for cycle in ordered}) != len(ordered)
            or any(first.ends_at > second.starts_at for first, second in zip(ordered, ordered[1:]))
        ):
            raise ProposalLifecycleError("VERIFICATION_CYCLE_INVALID", "需要至少两个标识不同且不重叠的评测周期")
        detail = {"phase": "START", "cycles": [cycle.model_dump(mode="json") for cycle in ordered]}

        def decide(record: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(actor_id, record)
            previous = _events(record, "START")
            if previous:
                if previous[0].detail == detail:
                    return previous[0]
                raise ProposalLifecycleError("VERIFICATION_CYCLE_CONFLICT", "本提案的观察窗口已锁定")
            if record.status is not ProposalStatus.APPLIED:
                raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "只有已生效提案可启动验证")
            _require_change_for_verification(record)
            plan_event, plan = _plan(record)
            required_periods = plan.gain_policy.observation_periods if plan.gain_policy else 2
            if len(ordered) != required_periods:
                raise ProposalLifecycleError("VERIFICATION_CYCLE_INVALID", f"锁定方案要求 {required_periods} 个周期")
            _, receipt = _applied_implementation(record)
            _check_baseline(plan, receipt)
            if (
                ordered[0].starts_at < max(plan_event.occurred_at, receipt.effective_at)
                or ordered[0].ends_at <= utcnow()
            ):
                raise ProposalLifecycleError("VERIFICATION_CYCLE_INVALID", "观察窗口需在方案锁定和变更生效后")
            return _new_event(record, "VERIFICATION", actor_id, ProposalStatus.VERIFYING, detail)

        return self._append(proposal_ref, decide)

    def request_retest(self, proposal_ref: str, *, actor_id: str, cycle_id: str) -> VerificationRequest:
        """先持久化请求标识，再向 Metric 提交一次。后续凭原标识查证。"""
        def decide(record: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(actor_id, record)
            previous = _events(record, "REQUEST", cycle_id)
            if previous:
                return previous[0]
            if record.status is not ProposalStatus.VERIFYING:
                raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "只有验证中的提案可以请求复测")
            _require_change_for_verification(record)
            cycle = _cycle(record, cycle_id)
            if not cycle.starts_at <= utcnow() < cycle.ends_at:
                raise ProposalLifecycleError("VERIFICATION_CYCLE_NOT_ACTIVE", "当前时间不在指定评测周期")
            if self._submit_retest is None:
                raise ProposalLifecycleError("METRIC_SUBMISSION_UNAVAILABLE", "需要配置 Metric 复测入口")
            return _new_event(
                record, "VERIFICATION", actor_id, ProposalStatus.VERIFYING,
                {"phase": "REQUEST", "cycle_id": cycle_id, "request_id": "retest:" + uuid4().hex},
            )

        return self._submit_registered(self._append(proposal_ref, decide), actor_id, cycle_id)

    def request_rollback_retest(
        self, proposal_ref: str, *, actor_id: str, rollback_ref: str, window: timedelta = timedelta(days=1),
        reason: str | None = None,
    ) -> VerificationRequest:
        """成功回执只登记一次复测，测量恢复后版本并沿用原验证方案的基线。"""
        _identifier(rollback_ref)
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ProposalLifecycleError("VERIFICATION_REASON_INVALID", "复测原因须为非空文本")
        if window <= timedelta():
            raise ProposalLifecycleError("VERIFICATION_CYCLE_INVALID", "撤销复测窗口须大于零")
        cycle_id = f"rollback:{rollback_ref}"

        def decide(record: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(actor_id, record)
            previous = _events(record, "REQUEST", cycle_id)
            if previous:
                if previous[0].detail.get("rollback_ref") == rollback_ref:
                    return previous[0]
                raise ProposalLifecycleError("VERIFICATION_CYCLE_CONFLICT", "周期已关联不同的复测请求")
            rollback = next(
                (event for event in record.later_events
                 if event.event_ref == rollback_ref and event.event_type == "ROLLBACK"
                 and event.detail and event.detail["rollback_status"] == RollbackStatus.SUCCEEDED.value),
                None,
            )
            if rollback is None:
                raise ProposalLifecycleError("ROLLBACK_RECEIPT_REQUIRED", "需要已保存的成功撤销回执")
            plan_event, plan = _plan(record)
            _check_baseline(plan, _applied_implementation(record)[1])
            if self._submit_retest is None:
                raise ProposalLifecycleError("METRIC_SUBMISSION_UNAVAILABLE", "需要配置 Metric 复测入口")
            now = utcnow()
            cycle = VerificationCycle(cycle_id=cycle_id, starts_at=now, ends_at=now + window)
            detail = {
                "phase": "REQUEST", "cycle_id": cycle_id, "request_id": "retest:" + uuid4().hex,
                "rollback_ref": rollback_ref, "plan_ref": plan_event.event_ref,
                "system_version": rollback.detail["receipt"]["after_version"],
                "cycle": cycle.model_dump(mode="json"),
            }
            if reason is not None:
                detail["reason"] = reason.strip()
            return _new_event(record, "VERIFICATION", actor_id, record.status, detail)

        return self._submit_registered(self._append(proposal_ref, decide), actor_id, cycle_id)

    def advance_rollback(
        self, proposal_ref: str, *, rollback_ref: str, actor_id: str, reviewer_id: str,
    ) -> ProposalEventResult | None:
        """推进同一成功回执的后续观察。保留原变更结论，独立记录恢复后的基线差值。"""
        first_id = f"rollback:{rollback_ref}"
        record = self._record(proposal_ref)
        self._authorize(actor_id, record)
        first = _request(record, first_id)
        if (_events(record, "REQUEST", first_id)[0].detail.get("rollback_ref") != rollback_ref
                or record.rollback_status is not RollbackStatus.SUCCEEDED):
            raise ProposalLifecycleError("ROLLBACK_RECEIPT_REQUIRED", "缺少匹配的成功撤销回执")
        plan_event, plan = _plan(record)
        period = first.cycle.ends_at - first.cycle.starts_at
        count = plan.gain_policy.observation_periods if plan.gain_policy else 2
        observations = []
        for index in range(count):
            cid = f"{first_id}:{index + 1}" if index else first_id
            start = first.cycle.starts_at + period * index
            end = start + period
            if utcnow() < start:
                return None
            requested = _events(record, "REQUEST", cid)
            if requested and requested[0].detail.get("rollback_ref") != rollback_ref:
                raise ProposalLifecycleError("VERIFICATION_CYCLE_CONFLICT", "撤销窗口已绑定其他复测")
            if not requested:
                cycle = VerificationCycle(cycle_id=cid, starts_at=start, ends_at=end)
                self._next_rollback_cycle(record, actor_id, cycle, first, rollback_ref, plan_event.event_ref)
            result = self.refresh_retest(proposal_ref, actor_id=actor_id, cycle_id=cid)
            if not _is_comparable(result.event) or utcnow() < end:
                return None
            record = result.record
            observations.append(result.event)

        def finish(current: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(reviewer_id, current, judgment=True)
            previous = _events(current, "ROLLBACK_REVIEW", first_id)
            if previous:
                return previous[0]
            comparisons = []
            for event in observations:
                batch = VerificationMetricBatch.model_validate(event.detail["batch"])
                for code in plan.metric_ids:
                    before, after = plan.baseline.by_metric[code].value, batch.by_metric[code].value
                    comparisons.append({
                        "metric_id": code, "cycle_id": event.detail["cycle_id"],
                        "baseline": before, "restored": after,
                        "delta": str(Decimal(str(after)) - Decimal(str(before))),
                    })
            detail = {
                "phase": "ROLLBACK_REVIEW", "cycle_id": first_id, "rollback_ref": rollback_ref,
                "plan_ref": plan_event.event_ref, "comparisons": comparisons,
                "observation_refs": [event.event_ref for event in observations],
            }
            return _new_event(current, "VERIFICATION", reviewer_id, current.status, detail)

        return self._append(proposal_ref, finish)

    def _next_rollback_cycle(
        self, record: ProposalRecord, actor_id: str, cycle: VerificationCycle,
        first: VerificationRequest, rollback_ref: str, plan_ref: str,
    ) -> None:
        def decide(current: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(actor_id, current)
            previous = _events(current, "REQUEST", cycle.cycle_id)
            if previous:
                return previous[0]
            if not cycle.starts_at <= utcnow() < cycle.ends_at:
                raise ProposalLifecycleError("VERIFICATION_CYCLE_MISSED", "撤销复测已错过观察窗口")
            if self._submit_retest is None:
                raise ProposalLifecycleError("METRIC_SUBMISSION_UNAVAILABLE", "需要配置 Metric 复测入口")
            return _new_event(current, "VERIFICATION", actor_id, current.status, {
                "phase": "REQUEST", "cycle_id": cycle.cycle_id, "request_id": "retest:" + uuid4().hex,
                "rollback_ref": rollback_ref, "plan_ref": plan_ref,
                "system_version": first.system_version, "cycle": cycle.model_dump(mode="json"),
            })

        registered = self._append(record.proposal_ref, decide)
        self._submit_registered(registered, actor_id, cycle.cycle_id)

    def _submit_registered(
        self, registered: ProposalEventResult, actor_id: str, cycle_id: str,
    ) -> VerificationRequest:
        request = _request(registered.record, cycle_id)
        if not registered.created:
            return request
        # A provider may perform an external durable side effect (for example
        # claim a retest task/run a metrics runner).  Hosts with transactional
        # storage inject a checkpoint so the request id is durable BEFORE that
        # side effect; recovery then reuses this exact id, never a new uuid.
        if self._before_submit is not None:
            self._before_submit(request.model_copy(deep=True))
        proposal_ref = request.binding.proposal_ref
        assert self._submit_retest is not None
        try:
            task_id = self._submit_retest(request.model_copy(deep=True))
        except (TimeoutError, ConnectionError):
            task_id = None
        if task_id is None:
            observed = self._record_observation(proposal_ref, actor_id, cycle_id, None, "SUBMISSION_UNKNOWN")
            return _request(observed.record, cycle_id)
        _identifier(task_id)

        def record_task(current: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(actor_id, current)
            known = _task_id(current, cycle_id)
            if known is not None and known != task_id:
                raise ProposalLifecycleError("METRIC_TASK_CONFLICT", "同一复测请求关联了不同任务")
            if known is not None:
                return (_events(current, "TASK", cycle_id) or _events(current, "OBSERVATION", cycle_id))[-1]
            return _new_event(
                current, "VERIFICATION", actor_id, current.status,
                {"phase": "TASK", "cycle_id": cycle_id, "request_id": request.binding.request_id, "task_id": task_id},
            )

        updated = self._append(proposal_ref, record_task)
        return _request(updated.record, cycle_id)

    def get_retest(self, proposal_ref: str, cycle_id: str) -> ProposalLifecycleEvent | None:
        """按周期回读最近的进度或结果事件。"""
        record = self._record(proposal_ref)
        return next(
            (event for event in reversed(record.later_events)
             if event.event_type == "VERIFICATION" and event.detail
             and event.detail.get("cycle_id") == cycle_id),
            None,
        )

    def refresh_retest(self, proposal_ref: str, *, actor_id: str, cycle_id: str) -> ProposalEventResult:
        """按已保存的请求查询 Metric，保留不可用结果与原因。"""
        record = self._record(proposal_ref)
        self._authorize(actor_id, record)
        request = _request(record, cycle_id)
        observed = _events(record, "OBSERVATION", cycle_id)
        if observed and _is_comparable(observed[-1]):
            return ProposalEventResult(record, observed[-1], created=False)
        if self._lookup_retest is None:
            raise ProposalLifecycleError("METRIC_QUERY_UNAVAILABLE", "需要配置 Metric 复测查询")
        pending_reason = "RESULT_PENDING"
        if request.task_id is None and observed and observed[-1].detail["issues"] == ["SUBMISSION_UNKNOWN"]:
            pending_reason = "SUBMISSION_UNKNOWN"
        try:
            source = self._lookup_retest(request.model_copy(deep=True))
        except (TimeoutError, ConnectionError):
            source, pending_reason = None, "RESULT_QUERY_UNKNOWN"
        except ValidationError:
            source, pending_reason = None, "METRIC_RESULT_INVALID"
        try:
            batch = _metric_batch(source) if source is not None else None
        except ProposalLifecycleError:
            batch, pending_reason = None, "METRIC_RESULT_INVALID"
        if batch is not None and request.task_id is None:
            # The submit response was lost (SUBMISSION_UNKNOWN) but a later
            # lookup proved the provider accepted the request under its
            # idempotency key.  Persist the recovered TASK evidence before the
            # observation so the durable chain is REQUEST -> TASK -> OBSERVATION
            # and every later replay reuses that task id.
            self._record_recovered_task(proposal_ref, actor_id, cycle_id, request, batch)
        return self._record_observation(proposal_ref, actor_id, cycle_id, batch, pending_reason)

    def _record_recovered_task(
        self, proposal_ref: str, actor_id: str, cycle_id: str,
        request: VerificationRequest, batch: VerificationMetricBatch,
    ) -> None:
        """Backfill TASK evidence when a lookup reveals a previously unknown task.

        Only a valid batch that is bound to the exact original request and
        does not reuse the baseline task may be promoted.  Any conflicting
        already-recorded task id is rejected instead of being overwritten.
        """
        task_id = batch.task_id
        if (
            batch.retest != request.binding
            or batch.is_mock != request.is_mock
            or batch.scope.target_id != request.scope.target_id
            or not isinstance(task_id, str) or not task_id.strip()
            or task_id == request.source_task_id
        ):
            return

        def decide(current: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(actor_id, current)
            known = _task_id(current, cycle_id)
            if known is not None:
                if known != task_id:
                    raise ProposalLifecycleError("METRIC_TASK_CONFLICT", "同一复测请求关联了不同任务")
                return (_events(current, "TASK", cycle_id)
                        or _events(current, "OBSERVATION", cycle_id))[-1]
            return _new_event(
                current, "VERIFICATION", actor_id, current.status,
                {"phase": "TASK", "cycle_id": cycle_id,
                 "request_id": request.binding.request_id, "task_id": task_id},
            )

        self._append(proposal_ref, decide)

    def _record_observation(
        self, proposal_ref: str, actor_id: str, cycle_id: str,
        batch: VerificationMetricBatch | None, pending_reason: str,
    ) -> ProposalEventResult:
        def decide(record: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(actor_id, record)
            request = _request(record, cycle_id)
            previous = _events(record, "OBSERVATION", cycle_id)
            last = previous[-1] if previous else None
            if batch is not None and (
                batch.retest != request.binding or batch.is_mock != request.is_mock
                or batch.scope.target_id != request.scope.target_id
                or request.task_id is not None and batch.task_id != request.task_id
            ):
                if last and _is_comparable(last):
                    raise ProposalLifecycleError("METRIC_RESULT_CONFLICT", "复测回包与已确认请求不一致")
                snapshot, issues = None, ["RESULT_BINDING_MISMATCH"]
            elif batch is not None:
                _, plan = _plan(record)
                snapshot, issues = batch.model_dump(mode="json"), _observation_issues(batch, request, plan)
                if batch.batch_id == plan.baseline.batch_id:
                    issues.append("BASELINE_REUSED_AS_RETEST")
                for observed in _events(record, "OBSERVATION"):
                    stored = observed.detail["batch"]
                    if stored is not None and stored["batch_id"] == batch.batch_id:
                        if observed.detail["cycle_id"] != cycle_id or stored != snapshot:
                            raise ProposalLifecycleError("METRIC_BATCH_CONFLICT", "批次已关联其他周期或不同结果")
                        return observed
            else:
                if last and last.detail["batch"] is not None:
                    return last
                snapshot, issues = None, [pending_reason]
            detail = {
                "phase": "OBSERVATION", "cycle_id": cycle_id, "request_id": request.binding.request_id,
                "batch": snapshot, "issues": issues,
            }
            if last and last.detail == detail:
                return last
            if last and _is_comparable(last):
                raise ProposalLifecycleError("METRIC_RESULT_CONFLICT", "本周期已有锁定的可比结果")
            if "rollback_ref" not in _events(record, "REQUEST", cycle_id)[0].detail:
                if record.status is not ProposalStatus.VERIFYING:
                    raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "当前状态无法保存复测观察")
                _require_change_for_verification(record)
            return _new_event(record, "VERIFICATION", actor_id, record.status, detail)

        return self._append(proposal_ref, decide)

    def record_verdict(
        self, proposal_ref: str, *, actor_id: str, verdict: ProposalStatus, reason: str
    ) -> ProposalEventResult:
        """授权人使用锁定周期的可比结果作出判定，事务内生成档案。"""
        if not isinstance(verdict, ProposalStatus) or verdict not in _VERDICTS:
            raise ProposalLifecycleError("VERIFICATION_VERDICT_INVALID", "最终判定须为收益成立或已证伪")
        if not isinstance(reason, str) or not reason.strip():
            raise ProposalLifecycleError("VERIFICATION_REASON_REQUIRED", "人工收益判定需要理由")
        reason = reason.strip()

        def decide(record: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(actor_id, record, judgment=True)
            previous = _events(record, "VERDICT")
            if previous:
                event = previous[0]
                if event.actor == actor_id and event.resulting_status == verdict.value and event.detail["reason"] == reason:
                    return event
                raise ProposalLifecycleError("VERIFICATION_VERDICT_CONFLICT", "本提案已有收益判定")
            observations = _closed_observations(record)
            return _new_event(
                record, "VERIFICATION", actor_id, verdict,
                _verdict_detail(record, reason, observations),
            )

        return self._append(proposal_ref, decide)

    def evaluate_gain(self, proposal_ref: str, *, actor_id: str) -> ProposalEventResult:
        """调度到期后依据锁定的阈值判定，每个周期的指定指标均须达标。"""
        def decide(record: ProposalRecord) -> ProposalLifecycleEvent:
            self._authorize(actor_id, record, judgment=True)
            previous = _events(record, "VERDICT")
            if previous:
                event = previous[0]
                if event.actor == actor_id and event.detail.get("decision_kind") == "AUTO_GAIN":
                    return event
                raise ProposalLifecycleError("VERIFICATION_VERDICT_CONFLICT", "本提案已有收益判定")
            _, plan = _plan(record)
            policy = plan.gain_policy
            if policy is None:
                raise ProposalLifecycleError("VERIFICATION_GAIN_POLICY_REQUIRED", "需在锁定方案中指定收益阈值")
            observations = _closed_observations(record)
            result = evaluate_benefit_falsification(
                observations=[
                    (
                        event.detail["cycle_id"],
                        VerificationMetricBatch.model_validate(event.detail["batch"]).by_metric,
                    )
                    for event in observations
                ],
                baseline=plan.baseline.by_metric,
                policy=policy,
            )
            detail = _verdict_detail(record, result.reason, observations)
            detail.update(
                decision_kind="AUTO_GAIN",
                comparisons=[comparison.as_detail() for comparison in result.comparisons],
                rollback_required=result.rollback_required,
            )
            return _new_event(record, "VERIFICATION", actor_id, result.verdict, detail)

        return self._append(proposal_ref, decide)
