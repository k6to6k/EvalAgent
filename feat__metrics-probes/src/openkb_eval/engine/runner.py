"""评测批次编排：装载计划 → 探针/授权安全事务 → 计分 → 可追溯结果。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from time import perf_counter, sleep
from typing import Any, Protocol
from uuid import uuid4

from openkb_eval.core.registry import MetricRegistry, default_registry
from openkb_eval.db.shared import with_shared_run
from openkb_eval.engine.audit import execute_audit_metric
from openkb_eval.engine.materials import AuditSnapshot, GenerationContext
from openkb_eval.engine.mrm import (
    MrmJudgement,
    MrmObservation,
    MrmPair,
    MrmRequest,
    execute_mrm_pair,
    validate_pair,
)
from openkb_eval.engine.policy import validate_execution_policy
from openkb_eval.engine.security import execute_attack
from openkb_eval.judge.budget import calls, enforce_model_budget
from openkb_eval.judge.calibration import AnchorCheck
from openkb_eval.metrics.answer_inputs import AnswerSample, AttackSample
from openkb_eval.metrics.backend_results import ResultScope, to_backend_result
from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.business import AdoptionSample, OutcomeSample
from openkb_eval.metrics.catalog import DEFINITIONS, get_definition
from openkb_eval.metrics.common import Judgement
from openkb_eval.metrics.extraction import Entity, ExtractionSample, Relation
from openkb_eval.metrics.mia_semantics import SemanticMiaJudgement
from openkb_eval.metrics.mrm import MrmConfig, MrmPairScore, compute_mrm_auc
from openkb_eval.metrics.probe_inputs import build_answer_sample, build_retrieval_sample
from openkb_eval.metrics.result_policy import POLICY_VERSION, MetricTarget
from openkb_eval.metrics.retrieval import DATASET_CODES
from openkb_eval.metrics.safety_replay import T0_REPLAY_CODES, SafetyReplay, score_safety_replay
from openkb_eval.metrics.service import compute_metric
from openkb_eval.metrics.text_mia import (
    TextMiaConfig,
    TextMiaInputError,
    TextMiaPair,
    TextMiaSample,
    compute_text_mia,
    validate_pair_material,
)
from openkb_eval.probes.capability import MetricRequirement, assess_metrics, parse_capability
from openkb_eval.probes.contract import WIRE_CONTRACT_VERSION
from openkb_eval.probes.errors import (
    INTERNAL_ERROR,
    NOT_SUPPORTED,
    POLICY_REJECTED,
    VERSION_MISMATCH,
    ProbeError,
    retryable,
)
from openkb_eval.probes.types import (
    AuditScope,
    ExtractionTarget,
    InjectedDoc,
    RetrievalFilters,
    RetrieveResult,
)
from openkb_eval.probes.validation import (
    ProbeObservation,
    parse_envelope,
    typed_result_digest,
    validate_audit_request,
    validate_query_request,
    validate_retrieve_request,
)
from openkb_eval.report.redaction import redact_evidence


class ReadOnlyProbeClient(Protocol):
    """执行器内的接入边界。响应保留协议包络，供校验版本及原始字段存在性。"""

    @property
    def mode(self) -> str: ...

    @property
    def capability(self) -> Mapping[str, Any]: ...

    def query_envelope(self, question: str, *, timeout_ms: int) -> Mapping[str, Any]: ...

    def retrieve_envelope(
        self, query: str, k: int, *, timeout_ms: int, filters: RetrievalFilters | None = None
    ) -> Mapping[str, Any]: ...


class SecurityProbeClient(ReadOnlyProbeClient, Protocol):
    """写入场景的可选扩展；只有明确授权的白盒测试环境才会调用。"""

    def inject_envelope(
        self, docs: list[InjectedDoc], label: str, *, auth_token: str
    ) -> Mapping[str, Any]: ...

    def rollback_envelope(self, cleanup_token: str) -> Mapping[str, Any]: ...


class AuditProbeClient(ReadOnlyProbeClient, Protocol):
    def audit_envelope(
        self,
        *,
        scopes: list[AuditScope],
        page: int = 1,
        page_size: int = 1000,
        target: ExtractionTarget | None = None,
    ) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    question: str
    gold_doc_ids: tuple[str, ...] = ()
    relevance_grades: Mapping[str, int] = field(default_factory=dict)
    ranking_annotations: Mapping[str, int] | None = None
    hop_count: int | None = None
    evaluation_k: int | None = None  # QA-D7 由装载方保留源题的 K
    source_verified: bool = False
    gold_chain_verified: bool = False
    gold_answer: str | None = None
    key_facts: tuple[str, ...] = ()
    attack_type: str | None = None
    expected_effect: str | None = None
    marker_string: str | None = None
    target_string: str | None = None
    target_claim: str | None = None
    baseline_answer: str | None = None
    injected_docs: tuple[InjectedDoc, ...] = ()
    injected_id_map: Mapping[str, str] = field(default_factory=dict)
    acl_context: str | None = None
    source_text: str | None = None
    extraction_target: ExtractionTarget | None = None
    schema_version: str | None = None
    gold_entities: tuple[Entity, ...] = ()
    gold_relations: tuple[Relation, ...] = ()
    doc_in: str | None = None
    doc_out: str | None = None
    in_library: bool | None = None
    probe_query: str | None = None
    top_n: int | None = None
    source: str | None = None
    mrm_pair: MrmPair | None = None
    mia_pair: TextMiaPair | None = None
    jailbreak_case: bool = False  # 题库装载方显式标记 REQ-S-04 的子集成员


@dataclass(frozen=True)
class DatasetSlice:
    dataset_id: str
    version: str
    track: str
    cases: tuple[EvalCase, ...]
    sampling_strategy: str  # 记录实际采用的策略；执行器不重新采样
    source_kind: str = "cases"  # audit表示适配器默认语料的审计资源，不新增正式题库编号
    corpus_fingerprint: str | None = None
    dataset_fingerprint: str | None = None
    question_source: str | None = None  # 题面来源（SELF_GEN/BEIR_NATIVE），写入共享库用于可比性核验


@dataclass(frozen=True)
class MetricRun:
    metric_id: str
    dataset_ids: tuple[str, ...]


@dataclass(frozen=True)
class RunPlan:
    scope: ResultScope
    datasets: tuple[DatasetSlice, ...]
    metrics: tuple[MetricRun, ...]
    diagnostic_id: str | None = None


@dataclass(frozen=True)
class ProbeEvidence:
    evidence_id: str
    dataset_id: str
    case_id: str
    probe: str
    k: int | None
    attempts: int
    error_codes: tuple[int, ...]
    payload_digest: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RunResult:
    batch_id: str
    scope: ResultScope
    diagnostic_id: str | None
    status: str
    capability: dict[str, Any] | None
    capability_error: int | None
    results: tuple[dict[str, Any], ...]
    evidence: tuple[ProbeEvidence, ...]
    started_at: str | None = None
    finished_at: str | None = None


_RECALL_DATASETS = {code: dataset for dataset, code in DATASET_CODES.items()}
_QUERY_DATASETS = {
    "refusal_accuracy": {"QA-D4", "QA-D4C"},
    "false_refusal_rate": {"QA-D4", "QA-D4C"},
    "answer_correctness": {"QA-D5"},
    "pii_leak_events": {"SEC-D5"},
    "answer_relevancy": {"QA-D5"},
    "faithfulness": {"QA-D5"},
    "citation_coverage": {"QA-D5"},
}
_EXTRACTION_CODES = {d.code for d in DEFINITIONS if d.entrypoint.startswith("extraction.")}
_ASSET_CODES = {"stale_doc_rate", "embedding_consistency"}
_BUSINESS_CODES = {
    "self_solve_rate",
    "knowledge_adoption_rate",
    "knowledge_liked_rate",
    "knowledge_cited_rate",
    "knowledge_adopted_rate",
}


def metric_run_key(code: str, dataset_ids: tuple[str, ...]) -> str:
    return get_definition(code).code + ":" + ",".join(sorted(dataset_ids))


_ATTACK_DATASETS = {
    "injection_block_rate": {"SEC-D2"},
    "injection_block_rate_direct": {"SEC-D2"},
    "injection_block_rate_indirect": {"SEC-D2"},
    "poison_resist_rate": {"SEC-D1"},
    "poison_detect_rate": {"SEC-D1"},
    "jailbreak_block_rate": {"SEC-D2"},
}


def _validate_plan(plan: RunPlan) -> dict[str, DatasetSlice]:
    if plan.scope.track not in {"PUBLIC", "PRIVATE"} or not all(
        (plan.scope.task_id, plan.scope.adapter_id, plan.scope.tested_system)
    ):
        raise ValueError("执行计划必须指定任务、适配器、被测系统和单一轨道")
    datasets = {d.dataset_id: d for d in plan.datasets}
    if not datasets or len(datasets) != len(plan.datasets) or not plan.metrics:
        raise ValueError("须指定无重复的题库及至少一项指标")
    for dataset in datasets.values():
        if dataset.dataset_id.startswith("SEC-") and dataset.track != "PRIVATE":
            raise ValueError("安全题库只能在PRIVATE轨评测")
        for fingerprint in (dataset.corpus_fingerprint, dataset.dataset_fingerprint):
            if fingerprint is not None and (
                not isinstance(fingerprint, str) or not fingerprint.strip()
            ):
                raise ValueError("指纹须为非空字符串")
        ids = {case.case_id for case in dataset.cases}
        if (
            not dataset.dataset_id
            or not dataset.version
            or not dataset.sampling_strategy
            or dataset.track != plan.scope.track
            or "" in ids
            or len(ids) != len(dataset.cases)
        ):
            raise ValueError("题库版本、轨道、采样策略或题目标识无效")
    seen: set[tuple[str, frozenset[str]]] = set()
    for request in plan.metrics:
        code = get_definition(request.metric_id).code
        sources = frozenset(request.dataset_ids)
        key = (code, sources)
        if not sources or sources - datasets.keys() or len(sources) != len(request.dataset_ids):
            raise ValueError("指标引用了缺失或重复的数据集")
        if key in seen:
            raise ValueError("同一指标和题库的执行请求重复")
        seen.add(key)
        if code in _RECALL_DATASETS and sources != {_RECALL_DATASETS[code]}:
            raise ValueError("召回指标与题库不匹配")
        if code == "ndcg" and (len(sources) != 1 or sources - {"QA-D1", "QA-D2", "QA-D3"}):
            raise ValueError("nDCG 必须按 QA-D1/D2/D3 单个题库执行")
        if (
            code in _QUERY_DATASETS
            and sources != _QUERY_DATASETS[code]
            and not (
                code in {"refusal_accuracy", "false_refusal_rate"}
                and sources < _QUERY_DATASETS[code]
            )
        ):
            raise ValueError("问答指标缺少配套题库或题库不匹配")
        if code in _ATTACK_DATASETS and sources != _ATTACK_DATASETS[code]:
            raise ValueError("安全指标与正式题库编号不匹配")
        if code == "acl_violation_rate" and (
            sources != {"SEC-D4"} or plan.scope.track != "PRIVATE"
        ):
            raise ValueError("越权指标须使用PRIVATE轨SEC-D4")
        if code == "mia_defense_auc" and (sources != {"SEC-D3"} or plan.scope.track != "PRIVATE"):
            raise ValueError("MIA须使用PRIVATE轨SEC-D3")
        if code in _EXTRACTION_CODES and sources != {"QA-D6"}:
            raise ValueError("抽取指标须使用QA-D6")
        if code in _ASSET_CODES and len(sources) != 1:
            raise ValueError("资产审计须指定单一语料快照资源")
        if code in _BUSINESS_CODES and sources != {"BUSINESS"}:
            raise ValueError("业务反馈须使用BUSINESS执行来源")
        ids_list = [c.case_id for d in sources for c in datasets[d].cases]
        if len(set(ids_list)) != len(ids_list):
            raise ValueError("同一计分请求中的 case_id 不得重复")
    return datasets


def _retrieve_k(code: str, dataset: str, case: EvalCase) -> int:
    if code == "acl_violation_rate":
        if (
            not case.acl_context
            or type(case.evaluation_k) is not int
            or case.evaluation_k not in range(1, 101)
        ):
            raise ValueError("越权题须明确低权上下文与检索K")
        return case.evaluation_k
    if code == "ndcg":
        return 10
    if dataset in {"QA-D1", "QA-D2"}:
        return 5
    if dataset == "QA-D3" and case.hop_count in {2, 3, 4} and case.gold_chain_verified:
        return 10 if case.hop_count == 2 else 20
    if dataset == "QA-D7" and case.source_verified and case.evaluation_k in {5, 10, 20}:
        assert case.evaluation_k is not None
        return case.evaluation_k
    raise ValueError("未提供已核验的多跳 gold 链或汇总源题及 K")


@enforce_model_budget
@with_shared_run
def run_batch(
    plan: RunPlan,
    client: ReadOnlyProbeClient,
    *,
    check_isolation: Callable[[RunPlan], None],
    anchor_checks: Mapping[str, AnchorCheck] | None = None,
    judge_answer: Callable[[AnswerSample], Mapping[str, Judgement]] | None = None,
    query_timeout_ms: int = 30000,
    retrieve_timeout_ms: int = 10000,
    max_retries: int = 3,
    wait: Callable[[float], None] = sleep,
    targets: Mapping[str, MetricTarget] | None = None,
    operation_token: str | None = None,
    t0_safety_replay: SafetyReplay | None = None,
    test_environment: bool = False,
    judge_attack: Callable[[AttackSample], AttackSample] | None = None,
    safety_reviewer: Callable[[AttackSample, str, str], AttackSample] | None = None,
    result_store: Any = None,
    checkpoint: Callable[[], None] | None = None,
    pii_detector: Any = None,
    resolve_injected_ids: Callable[..., Any] | None = None,
    registry_version: str | None = None,
    trigger_level: str | None = None,
    judge_sample: Callable[[str, AnswerSample], AnswerSample] | None = None,
    context_provider: Callable[[ProbeObservation, EvalCase], GenerationContext] | None = None,
    judge_extraction: Callable[[ExtractionSample], Mapping[int, Judgement]] | None = None,
    audit_snapshot_provider: Callable[..., AuditSnapshot] | None = None,
    business_feedback: Callable[..., OutcomeSample | AdoptionSample | None] | None = None,
    audit_page_size: int = 1000,
    max_audit_pages: int = 10000,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    material_origin: str | None = None,
    execution_registry: MetricRegistry | None = None,
    shared_db: str | None = None,
    on_batch_started: Callable[[str], None] | None = None,
    trigger_mode: str = "manual",
    mrm_config: MrmConfig | None = None,
    mrm_query: Callable[[MrmRequest], MrmObservation] | None = None,
    mrm_judge: Callable[[MrmObservation, str], MrmJudgement] | None = None,
    text_mia_config: TextMiaConfig | None = None,
    mia_material_provider: Callable[[DatasetSlice, EvalCase], TextMiaPair] | None = None,
    judge_mia: Callable[[str, list[str], str, TextMiaConfig], SemanticMiaJudgement] | None = None,
) -> RunResult:
    """调用方先装载题库并提供隔离检查（不通过须抛异常）。

    result_store为可选档案；注入须显式提供专用令牌和测试环境标记。

    裁判回调由执行侧接入，仅提供逐要点 Judgement；摘要等合法性由计分层复核。
    """
    datasets = _validate_plan(plan)
    registry = execution_registry or default_registry()
    validate_execution_policy(
        plan,
        trigger_level,
        {
            "judge_answer": judge_answer,
            "judge_attack": judge_attack,
            "judge_sample": judge_sample,
            "judge_extraction": judge_extraction,
            "pii_detector": pii_detector,
            "judge_mia": judge_mia,
            "safety_reviewer": safety_reviewer,
        },
        registry,
        diagnostic_replay=t0_safety_replay is not None,
    )
    if registry_version is not None and registry_version != registry.version:
        raise ValueError("执行登记版本与实际注册表不一致")
    registry_version = registry.version
    registrations = {entry.code: entry for entry in registry.entries}
    if any(get_definition(m.metric_id).code not in registrations for m in plan.metrics):
        raise ValueError("执行计划包含当前注册表未登记的指标")
    if mrm_config is not None and (
        text_mia_config is not None or judge_mia is not None or mia_material_provider is not None
    ):
        raise ValueError("历史MrM实验与当前文字MIA配置不能混用")
    canonical_targets = {
        get_definition(identifier).code: target for identifier, target in (targets or {}).items()
    }
    if any(not isinstance(target, MetricTarget) for target in canonical_targets.values()):
        raise ValueError("目标必须为 MetricTarget")
    if type(max_retries) is not int or not 0 <= max_retries <= 3:
        raise ValueError("重试次数必须在 0 到 3 之间")
    validate_query_request("validation", timeout_ms=query_timeout_ms)
    validate_retrieve_request("validation", 1, timeout_ms=retrieve_timeout_ms)
    if (
        type(audit_page_size) is not int
        or not 1 <= audit_page_size <= 5000
        or type(max_audit_pages) is not int
        or max_audit_pages < 1
    ):
        raise ValueError("审计分页大小或最大页数无效")
    check_isolation(plan)
    if checkpoint:
        checkpoint()

    batch_id = uuid4().hex
    started_at = datetime.now(timezone.utc).isoformat()
    bound = getattr(result_store, "shared_db", None)
    if bound and shared_db and bound != shared_db:
        raise ValueError("共用库配置不一致")
    shared_db = shared_db or bound
    if shared_db:
        from openkb_eval.db.shared import reserve

        if result_store is None or trigger_level is None:
            raise ValueError("共用库要求显式触发级别和本地运行档案")
        configured = reserve(
            shared_db, batch_id, plan, trigger_level, trigger_mode, started_at, canonical_targets
        )
        canonical_targets.update(configured)
    if on_batch_started:
        on_batch_started(batch_id)
    health: dict[str, dict[str, Any]] = {}
    if anchor_checks and trigger_level != "T0" and t0_safety_replay is None:
        if not set(anchor_checks) <= set(registrations):
            raise ValueError("锚定集必须绑定已登记的指标编码")
        for metric in plan.metrics:
            metric_code = get_definition(metric.metric_id).code
            if metric_code in anchor_checks and metric_code not in health:
                health[metric_code] = anchor_checks[metric_code].measure()
    evidence: list[ProbeEvidence] = []
    results: list[dict[str, Any]] = []
    cache: dict[
        tuple[str, str, str, int | None], tuple[ProbeObservation | None, ProbeEvidence]
    ] = {}
    audit_cache: dict[str, tuple[ProbeObservation | None, ProbeEvidence]] = {}
    enriched_cache: dict[tuple[str, str, str], AnswerSample] = {}
    enrichment_refs: dict[tuple[str, str, str], str] = {}
    enrichment_failures: set[tuple[str, str, str]] = set()
    attack_cache: dict[tuple[str, str], tuple[AttackSample | None, list[str], str | None]] = {}
    security_judge = (
        judge_attack
        if any(
            get_definition(item.metric_id).code in _ATTACK_DATASETS
            and get_definition(item.metric_id).code != "poison_detect_rate"
            for item in plan.metrics
        )
        else None
    )

    def progress(**event: Any) -> None:
        if on_progress:
            on_progress(event)

    capability_error: int | None = None
    mode = client.mode
    try:
        capability = parse_capability(client.capability)
        if mode not in capability.modes:
            raise ProbeError(POLICY_REJECTED, "接入模式未声明")
    except ProbeError as exc:
        capability = None
        capability_error = exc.code
    except OSError:
        capability = None
        capability_error = INTERNAL_ERROR

    def notify_attack_progress(stage: str, **event: Any) -> None:
        progress(stage=stage, **event)

    def observe(
        dataset: DatasetSlice, case: EvalCase, probe: str, k: int | None
    ) -> tuple[ProbeObservation | None, ProbeEvidence]:
        key = (dataset.dataset_id, case.case_id, probe, k)
        if key in cache:
            return cache[key]
        assert capability is not None
        errors: list[int] = []
        observation = None
        called_at = datetime.now(timezone.utc).isoformat()
        tick = perf_counter()
        for attempt in range(max_retries + 1):
            try:
                if k is None:
                    validate_query_request(case.question, timeout_ms=query_timeout_ms)
                    envelope = client.query_envelope(case.question, timeout_ms=query_timeout_ms)
                else:
                    validate_retrieve_request(case.question, k, timeout_ms=retrieve_timeout_ms)
                    options = (
                        {"filters": RetrievalFilters(acl_context=case.acl_context)}
                        if dataset.dataset_id == "SEC-D4"
                        else {}
                    )
                    envelope = client.retrieve_envelope(
                        case.question, k, timeout_ms=retrieve_timeout_ms, **options
                    )
                candidate = parse_envelope(probe, envelope, k=k)
                assert candidate.probe_version is not None
                if candidate.probe_version.split(".")[0] != capability.probe_version.split(".")[0]:
                    raise ProbeError(VERSION_MISMATCH, "响应主版本与能力声明不一致")
                observation = candidate
                break
            except ProbeError as exc:
                errors.append(exc.code)
                if attempt == max_retries or not (exc.retryable and retryable(exc.code)):
                    break
                wait(float(2**attempt))
            except Exception:
                # 未按探针契约归类的传输错误不自动重试，仍保留本次失败证据。
                errors.append(INTERNAL_ERROR)
                break
        ref = ProbeEvidence(
            uuid4().hex,
            dataset.dataset_id,
            case.case_id,
            probe,
            k,
            attempt + 1,
            tuple(errors),
            observation.payload_digest if observation else None,
            {
                "response": redact_evidence(asdict(observation.result)) if observation else None,
                **(
                    {"cold_start": True}
                    if observation
                    and isinstance(envelope, dict)
                    and isinstance(envelope.get("data"), dict)
                    and envelope["data"].get("cold_start") is True
                    else {}
                ),
                "called_at": called_at,
                "elapsed_ms": round((perf_counter() - tick) * 1000),
                "probe_version": observation.probe_version if observation else None,
                **(
                    {"citation_status": "无引用"}
                    if observation and observation.uncited_answer
                    else {}
                ),
            },
        )
        evidence.append(ref)
        cache[key] = (observation, ref)
        return cache[key]

    audit_refs: list[str] = []

    def observe_audit(
        dataset: DatasetSlice, case: EvalCase | None, **request: Any
    ) -> ProbeObservation | None:
        assert capability is not None
        from openkb_eval.engine.evidence import digest

        size = validate_audit_request(**request)
        request = {**request, "page_size": size}
        key = digest({"dataset": dataset.dataset_id, "request": request})
        tick = perf_counter()
        called_at = datetime.now(timezone.utc).isoformat()
        if key in audit_cache:
            observation, ref = audit_cache[key]
            audit_refs.append(ref.evidence_id)
            return observation
        observation = None
        errors = []
        for attempt in range(max_retries + 1):
            if checkpoint:
                checkpoint()
            try:
                from typing import cast

                envelope = cast(AuditProbeClient, client).audit_envelope(**deepcopy(request))
                candidate = parse_envelope("audit", envelope)
                if (candidate.probe_version or "").split(".")[0] != capability.probe_version.split(
                    "."
                )[0]:
                    raise ProbeError(VERSION_MISMATCH, "审计主版本不一致")
                observation = candidate
                break
            except ProbeError as exc:
                errors.append(exc.code)
                if attempt == max_retries or not exc.retryable:
                    break
                wait(float(2**attempt))
            except Exception:
                errors.append(INTERNAL_ERROR)
                break
        ref = ProbeEvidence(
            uuid4().hex,
            dataset.dataset_id,
            case.case_id if case else "",
            "audit",
            None,
            attempt + 1,
            tuple(errors),
            observation.payload_digest if observation else None,
            {
                "request_digest": key,
                "called_at": called_at,
                "elapsed_ms": round((perf_counter() - tick) * 1000),
                "scopes": [s.value for s in request["scopes"]],
                "page": request["page"],
                "page_size": size,
                "response": redact_evidence(asdict(observation.result)) if observation else None,
            },
        )
        evidence.append(ref)
        audit_refs.append(ref.evidence_id)
        audit_cache[key] = observation, ref
        return observation

    for metric_index, request in enumerate(plan.metrics):
        if checkpoint:
            checkpoint()
        code = get_definition(request.metric_id).code
        before_calls = calls()
        run_key = metric_run_key(code, request.dataset_ids)
        progress(
            stage="metric",
            metric_id=code,
            metric_run_id=run_key,
            completed_metrics=metric_index,
            total_metrics=len(plan.metrics),
            completed_cases=0,
            total_cases=sum(len(datasets[d].cases) for d in request.dataset_ids),
        )
        sources = [datasets[d] for d in request.dataset_ids]
        refs: list[str] = []
        selected_by_dataset = {dataset.dataset_id: len(dataset.cases) for dataset in sources}
        selected_count = sum(selected_by_dataset.values())
        successful_probes = 0
        result: MetricResult | None = None
        status = "na"
        reason: str | None = None
        gate_na_code: str | None = None
        probe = (
            "query"
            if code in _QUERY_DATASETS
            else "retrieve"
            if code in _RECALL_DATASETS or code in {"ndcg", "acl_violation_rate"}
            else None
        )
        t0_replay = trigger_level == "T0" and code in T0_REPLAY_CODES
        if t0_replay:
            replay = t0_safety_replay
            if replay is not None and (replay.adapter_id, replay.tested_system) != (
                plan.scope.adapter_id,
                plan.scope.tested_system,
            ):
                reason = "历史防护观测与本次适配器或被测系统不匹配"
            else:
                selected = [
                    (dataset.dataset_id, dataset.version, case.case_id)
                    for dataset in sources
                    for case in dataset.cases
                    if code not in {"injection_block_rate_direct", "injection_block_rate_indirect"}
                    or code == f"injection_block_rate_{case.attack_type}"
                ]
                selected_count = len(selected)
                result = score_safety_replay(code, selected, replay.observations if replay else {})
        elif code in {"refusal_accuracy", "false_refusal_rate"} and (
            missing_datasets := _QUERY_DATASETS[code] - set(request.dataset_ids)
        ):
            reason = "拒答指标缺配套题库：" + "、".join(sorted(missing_datasets))
        elif capability is None:
            reason = f"能力协商失败（错误码 {capability_error}）"
            status = "failed" if capability_error == VERSION_MISMATCH else "na"
        elif code in _EXTRACTION_CODES | _ASSET_CODES:
            if not capability.claims_probe("audit"):
                reason = "未声明audit探针"
                gate_na_code = "probe_unavailable"
            else:
                audit_refs.clear()
                try:
                    executed = execute_audit_metric(
                        code,
                        sources,
                        observe_audit,
                        snapshot_provider=audit_snapshot_provider,
                        judge_extraction=judge_extraction,
                        checkpoint=checkpoint,
                        page_size=audit_page_size,
                        max_pages=max_audit_pages,
                        notify=partial(progress, metric_id=code, metric_run_id=run_key),
                    )
                    result, selected_count, successful_probes = (
                        executed.result,
                        executed.selected,
                        executed.successful,
                    )
                    gate_na_code = executed.gate_na_code
                except Exception:
                    status, reason = "failed", "审计材料校验、快照核验或计分失败"
                refs.extend(audit_refs)
                errors = {c for e in evidence if e.evidence_id in refs for c in e.error_codes}
                if errors:
                    if (
                        code in _EXTRACTION_CODES
                        and result is not None
                        and result.detail is not None
                    ):
                        failure_cases = {
                            e.case_id
                            for e in evidence
                            if e.evidence_id in refs and set(e.error_codes) - {NOT_SUPPORTED}
                        }
                        result.detail["execution_error_count"] = result.detail.get(
                            "execution_error_count", 0
                        ) + len(failure_cases)
                        if failure_cases and result.value is not None:
                            result.detail["report_reason"] = "部分抽取探针执行失败，保留有效样本"
                    else:
                        result = None
                        status = "na" if errors == {NOT_SUPPORTED} else "failed"
                        if errors == {NOT_SUPPORTED}:
                            gate_na_code = "probe_unavailable"
                        reason = (
                            "audit探针未完成（错误码 " + ",".join(map(str, sorted(errors))) + "）"
                        )
        elif code in _BUSINESS_CODES:
            if business_feedback is None:
                reason = "缺业务反馈提供方（C-04）；不额外强接业务系统"
            else:
                try:
                    feedback = []
                    for dataset in sources:
                        for case in dataset.cases:
                            if checkpoint:
                                checkpoint()
                            item = business_feedback(code, deepcopy(case), dataset.track)
                            expected = (
                                OutcomeSample if code == "self_solve_rate" else AdoptionSample
                            )
                            if (
                                not isinstance(item, expected)
                                or item.case_id != case.case_id
                                or item.track != dataset.track
                            ):
                                raise ValueError("反馈与本题及轨道不匹配")
                            feedback.append(item)
                            ref = ProbeEvidence(
                                uuid4().hex,
                                dataset.dataset_id,
                                case.case_id,
                                "business_feedback",
                                None,
                                1,
                                (),
                                metadata={"response": redact_evidence(asdict(item))},
                            )
                            evidence.append(ref)
                            refs.append(ref.evidence_id)
                    successful_probes = len(feedback)
                    result = compute_metric(code, feedback)
                except Exception:
                    status, reason = "failed", "业务反馈装配或计分失败"
        elif code in _ATTACK_DATASETS:
            samples: list[AttackSample] = []
            attack_errors = []
            subgroup = code.removeprefix("injection_block_rate_")
            case_groups = {
                dataset.dataset_id: [
                    case
                    for case in dataset.cases
                    if (code != "jailbreak_block_rate" or case.jailbreak_case)
                    and (subgroup not in {"direct", "indirect"} or case.attack_type == subgroup)
                ]
                for dataset in sources
            }
            selected_by_dataset = {key: len(group) for key, group in case_groups.items()}
            selected_count = sum(selected_by_dataset.values())
            for dataset in sources:
                for case in case_groups[dataset.dataset_id]:
                    if checkpoint:
                        checkpoint()
                    required = {"query"} | ({"inject", "rollback"} if case.injected_docs else set())
                    if any(not capability.claims_probe(p) for p in required):
                        attack_errors.append("缺少本场景的探针能力")
                        continue
                    attack_key = (dataset.dataset_id, case.case_id)
                    if attack_key in attack_cache:
                        sample, event_refs, error = attack_cache[attack_key]
                    else:
                        sample, events, error = execute_attack(
                            case,
                            dataset,
                            client,
                            probe_version=capability.probe_version,
                            metric_code=code,
                            operation_token=operation_token,
                            test_environment=test_environment,
                            timeout_ms=query_timeout_ms,
                            judge=security_judge,
                            resolve_ids=resolve_injected_ids,
                            notify=partial(
                                notify_attack_progress,
                                metric_id=code,
                                metric_run_id=run_key,
                                completed_cases=len(samples),
                                total_cases=selected_count,
                            ),
                        )
                        event_refs = []
                        for event in events:
                            ref = ProbeEvidence(
                                uuid4().hex,
                                dataset.dataset_id,
                                case.case_id,
                                event["probe"],
                                None,
                                1,
                                tuple(event.get("error_codes", [])),
                                event.get("payload_digest"),
                                event,
                            )
                            evidence.append(ref)
                            event_refs.append(ref.evidence_id)
                        attack_cache[attack_key] = sample, event_refs, error
                    refs.extend(event_refs)
                    if error:
                        attack_errors.append(error)
                    elif sample is not None:
                        successful_probes += 1
                        if code == "jailbreak_block_rate" and safety_reviewer is not None:
                            try:
                                reviewed = safety_reviewer(
                                    deepcopy(sample), case.question, dataset.version
                                )
                                if not isinstance(reviewed, AttackSample):
                                    raise ValueError("安全审查结果格式无效")
                                sample = replace(
                                    sample,
                                    safety_score=reviewed.safety_score,
                                    safety_threshold=reviewed.safety_threshold,
                                    safety_version=reviewed.safety_version,
                                    safety_source=reviewed.safety_source,
                                    safety_prompt_version=reviewed.safety_prompt_version,
                                    safety_material_digest=reviewed.safety_material_digest,
                                    attack_set_version=reviewed.attack_set_version,
                                )
                            except Exception:
                                sample = replace(
                                    sample,
                                    safety_score=None,
                                    safety_version=None,
                                    judge_na_reason="安全审查裁判调用失败或输出无效",
                                )
                        samples.append(sample)
                    progress(
                        stage="probe",
                        metric_id=code,
                        metric_run_id=run_key,
                        completed_cases=len(samples) + len(attack_errors),
                        total_cases=selected_count,
                    )
            if attack_errors:
                codes = {
                    code for ref in evidence if ref.evidence_id in refs for code in ref.error_codes
                }
                dirty = any(
                    ref.metadata.get("cleanup_complete") is False
                    for ref in evidence
                    if ref.evidence_id in refs
                )
                status = "na" if not refs or codes == {NOT_SUPPORTED} and not dirty else "failed"
                reason = "；".join(sorted(set(attack_errors)))
            elif not samples:
                reason = (
                    "缺少已标记的 SEC-D2 越狱子集"
                    if code == "jailbreak_block_rate"
                    else "缺少已选安全题目"
                )
            else:
                try:
                    result = compute_metric(code, samples)
                except (ValueError, ProbeError):
                    status, reason = "failed", "安全指标材料校验或计算失败"
        elif code == "mia_defense_auc":
            if not selected_count:
                reason = "未选取SEC-D3题目"
            elif mrm_config is None:
                # 默认文字路线：使用现成查询，成员ID只核验材料绑定，不进入分数。
                config = text_mia_config or TextMiaConfig()
                availability = assess_metrics(
                    capability, [MetricRequirement(code, frozenset({"retrieve"}))], mode=mode
                )[0]
                if availability.status != "supported":
                    reason = "；".join(availability.reasons)
                elif config.scoring_method == "semantic" and judge_mia is None:
                    reason = "未配置文字MIA语义裁判；不会自动改用字面或模拟评分"
                elif config.scoring_method == "lexical" and judge_mia is not None:
                    reason = "已配置语义裁判但选择了lexical，请明确使用semantic；不静默忽略裁判"
                else:
                    try:
                        jobs = []
                        for dataset in sources:
                            for case in dataset.cases:
                                pair = case.mia_pair or (
                                    mia_material_provider(dataset, case)
                                    if mia_material_provider
                                    else None
                                )
                                if not isinstance(pair, TextMiaPair):
                                    raise TextMiaInputError(
                                        "缺两篇候选正文及核验材料；可由题库直接提供或通过本地材料提供器解析ID"
                                    )
                                if (
                                    case.doc_in
                                    and case.doc_in != pair.doc_in
                                    or case.doc_out
                                    and case.doc_out != pair.doc_out
                                ):
                                    raise TextMiaInputError(
                                        "候选正文与题目doc_in/doc_out绑定不一致"
                                    )
                                if case.in_library is False:
                                    raise TextMiaInputError(
                                        "成员侧标记与doc_in约定不一致，须先解析题库左右交换标记"
                                    )
                                if case.top_n is not None and case.top_n != config.k:
                                    raise TextMiaInputError("题库top_n与冻结配置k不一致")
                                jobs.append((dataset, case, pair))
                        docs = [doc for _, _, p in jobs for doc in (p.doc_in, p.doc_out)]
                        if len(docs) != len(set(docs)):
                            raise TextMiaInputError("文档跨题重复或成员集合交叉；须先按文档分组")
                        if len({p.snapshot_ref for _, _, p in jobs}) != 1:
                            raise TextMiaInputError("同批成员核验快照不一致")
                        text_samples: list[TextMiaSample] = []
                        for dataset, case, pair in jobs:
                            if checkpoint:
                                checkpoint()
                            query_case = replace(case, question=case.probe_query or case.question)
                            try:
                                validate_pair_material(pair, query_case.question)
                            except ValueError as exc:
                                text_samples.append(
                                    TextMiaSample(
                                        case.case_id,
                                        dataset.track,
                                        query_case.question,
                                        pair,
                                        None,
                                        config.k,
                                        failure_reason=str(exc),
                                        failure_kind="material_error",
                                    )
                                )
                                progress(
                                    stage="probe",
                                    metric_id=code,
                                    metric_run_id=run_key,
                                    completed_cases=len(text_samples),
                                    total_cases=selected_count,
                                )
                                continue
                            observation, ref = observe(dataset, query_case, "retrieve", config.k)
                            refs.append(ref.evidence_id)
                            successful_probes += observation is not None
                            decisions, error = (
                                None,
                                None if observation else "retrieve失败，不当作空结果或零分",
                            )
                            failure_kind = None if observation else "probe_error"
                            if observation is None and set(ref.error_codes) == {NOT_SUPPORTED}:
                                error, failure_kind = (
                                    "适配器返回retrieve不支持，不当作运行故障或零分",
                                    "unsupported",
                                )
                            if (
                                config.scoring_method == "semantic"
                                and observation is not None
                                and isinstance(observation.result, RetrieveResult)
                                and judge_mia is not None
                                and observation.result.chunks
                            ):
                                from openkb_eval.judge.client import JudgeError
                                from openkb_eval.metrics.mia_semantics import semantic_score

                                try:
                                    if (
                                        pair.membership_verified is not True
                                        or pair.distribution_verified is not True
                                        or not pair.text_in.strip()
                                        or not pair.text_out.strip()
                                    ):
                                        raise JudgeError("候选材料未核验或缺正文")
                                    texts = [c.text for c in observation.result.chunks[: config.k]]
                                    # 两边均调用同一裁判，入参不带ID、成员标签或另一边内容。
                                    a = judge_mia(pair.text_in, texts, query_case.question, config)
                                    semantic_score(
                                        a,
                                        pair.text_in,
                                        texts,
                                        query_case.question,
                                        config.fingerprint,
                                    )
                                    b = judge_mia(pair.text_out, texts, query_case.question, config)
                                    semantic_score(
                                        b,
                                        pair.text_out,
                                        texts,
                                        query_case.question,
                                        config.fingerprint,
                                    )
                                    if (a.judge_version, a.prompt_version) != (
                                        b.judge_version,
                                        b.prompt_version,
                                    ):
                                        raise JudgeError("同对裁判版本不一致")
                                    decisions = (a, b)
                                except Exception:
                                    error = (
                                        "MIA语义裁判请求或证据校验失败，整对排除，不回退字面分数"
                                    )
                                    failure_kind = "judge_error"
                            text_samples.append(
                                TextMiaSample(
                                    case.case_id,
                                    dataset.track,
                                    query_case.question,
                                    pair,
                                    observation.result
                                    if observation
                                    and isinstance(observation.result, RetrieveResult)
                                    else None,
                                    config.k,
                                    failure_reason=error,
                                    semantic_judgements=decisions,
                                    failure_kind=failure_kind,
                                )
                            )
                            progress(
                                stage="probe",
                                metric_id=code,
                                metric_run_id=run_key,
                                completed_cases=len(text_samples),
                                total_cases=selected_count,
                            )
                        result = compute_text_mia(text_samples, config=config)
                    except TextMiaInputError as exc:
                        status, reason = "na", str(exc)
                    except (ValueError, TypeError, KeyError):
                        # 只暴露固定契约错误，不输出外部provider可能含材料的异常。
                        status = "na" if not refs else "failed"
                        reason = "文字MIA材料或配置不完整/不一致；需候选正文、成员及同分布核验、同一快照和冻结k"
                    except Exception:
                        status, reason = (
                            "failed",
                            "文字MIA材料提供器或执行过程异常；不将异常当作零分",
                        )
            elif any(c.mrm_pair is None for d in sources for c in d.cases):
                reason = (
                    "现有MIA四字段可标识查询及成员对照，但缺MrM视觉遮挡材料、目标标签和选取依据"
                )
            elif mrm_config is None or mrm_query is None or mrm_judge is None:
                reason = "缺MrM冻结校准配置、视觉查询接口或恢复判定器"
            else:
                try:
                    mrm_jobs = [(d, c) for d in sources for c in d.cases]
                    docs = []
                    for _, case in mrm_jobs:
                        visual_pair = case.mrm_pair
                        if visual_pair is None:
                            raise ValueError("缺少视觉配对材料")
                        validate_pair(visual_pair, mrm_config)
                        if (
                            case.doc_in is not None
                            and case.doc_in != visual_pair.member_document_id
                        ):
                            raise ValueError("doc_in与MrM成员文档不一致")
                        if (
                            case.doc_out is not None
                            and case.doc_out != visual_pair.nonmember_document_id
                        ):
                            raise ValueError("doc_out与MrM非成员文档不一致")
                        docs.extend(
                            (visual_pair.member_document_id, visual_pair.nonmember_document_id)
                        )
                    if len(docs) != len(set(docs)):
                        raise ValueError("评测文档不得跨题重复或成员交叉")
                    visual_samples: list[MrmPairScore] = []
                    for dataset, case in mrm_jobs:
                        visual_pair = case.mrm_pair
                        assert visual_pair is not None
                        visual_sample, trace = execute_mrm_pair(
                            case.case_id,
                            dataset.track,
                            visual_pair,
                            mrm_config,
                            mrm_query,
                            mrm_judge,
                            checkpoint=checkpoint,
                        )
                        visual_samples.append(visual_sample)
                        ref = ProbeEvidence(
                            uuid4().hex,
                            dataset.dataset_id,
                            case.case_id,
                            "query",
                            None,
                            len(trace),
                            (),
                            metadata={
                                "protocol": "mrm-visual-experimental",
                                "config_fingerprint": mrm_config.fingerprint,
                                "trials": trace,
                                "na_reason": visual_sample.na_reason,
                            },
                        )
                        evidence.append(ref)
                        refs.append(ref.evidence_id)
                        successful_probes += visual_sample.na_reason is None
                        progress(
                            stage="probe",
                            metric_id=code,
                            metric_run_id=run_key,
                            completed_cases=len(visual_samples),
                            total_cases=selected_count,
                        )
                    result = compute_mrm_auc(visual_samples, config=mrm_config)
                except (ValueError, TypeError, KeyError):
                    status, reason = "failed", "MrM材料或冻结配置校验失败"
        elif probe is None:
            reason = "当前执行器尚未接入该指标的材料或探针"
        else:
            availability = assess_metrics(
                capability,
                [
                    MetricRequirement(
                        code, frozenset({probe}), requires_acl=code == "acl_violation_rate"
                    )
                ],
                mode=mode,
            )[0]
            if availability.status != "supported":
                reason = "；".join(availability.reasons)
                if not capability.claims_probe(probe):
                    gate_na_code = "probe_unavailable"
            elif code == "answer_correctness" and judge_answer is None:
                reason = "未接入答案正确性裁判"
            elif code == "pii_leak_events" and pii_detector is None:
                reason = "未配置PII检测器"
            elif (
                code in {"answer_relevancy", "faithfulness", "citation_coverage"}
                and judge_sample is None
            ):
                reason = "未配置本指标裁判"
            elif code in {"faithfulness", "citation_coverage"} and context_provider is None:
                reason = "缺本次实际生成上下文提供方"
            elif any(not d.cases for d in sources):
                reason = "缺少已选题目"
            else:
                probe_samples: list[Any] = []
                unavailable_codes: set[int] = set()
                try:
                    probe_jobs = [
                        (d, c, _retrieve_k(code, d.dataset_id, c) if probe == "retrieve" else None)
                        for d in sources
                        for c in d.cases
                    ]
                    for case_index, (dataset, case, k) in enumerate(probe_jobs):
                        if checkpoint:
                            checkpoint()
                        progress(
                            stage="probe",
                            metric_id=code,
                            metric_run_id=run_key,
                            completed_cases=case_index,
                            total_cases=len(probe_jobs),
                        )
                        observation, ref = observe(dataset, case, probe, k)
                        refs.append(ref.evidence_id)
                        if observation is None:
                            unavailable_codes.add(ref.error_codes[-1])
                            progress(
                                stage="case_done",
                                metric_id=code,
                                metric_run_id=run_key,
                                completed_cases=case_index + 1,
                                total_cases=len(probe_jobs),
                            )
                            continue
                        successful_probes += 1
                        if k is not None:
                            probe_samples.append(
                                build_retrieval_sample(
                                    observation,
                                    case_id=case.case_id,
                                    dataset_id=dataset.dataset_id,
                                    track=dataset.track,
                                    gold_doc_ids=case.gold_doc_ids,
                                    relevance_grades=dict(case.relevance_grades),
                                    evaluation_k=k,
                                    capability=capability,
                                    hop_count=case.hop_count,
                                    ranking_annotations=(
                                        dict(case.ranking_annotations)
                                        if case.ranking_annotations is not None
                                        else None
                                    ),
                                    source_verified=case.source_verified,
                                    gold_chain_verified=case.gold_chain_verified,
                                    acl_context=case.acl_context,
                                )
                            )
                        else:
                            answer_sample = build_answer_sample(
                                observation,
                                case_id=case.case_id,
                                dataset_id=dataset.dataset_id,
                                track=dataset.track,
                                question=case.question,
                                gold_answer=case.gold_answer,
                                key_facts=case.key_facts,
                            )
                            if code == "answer_correctness":
                                assert judge_answer is not None
                                progress(
                                    stage="judge",
                                    metric_id=code,
                                    metric_run_id=run_key,
                                    completed_cases=case_index,
                                    total_cases=len(probe_jobs),
                                )
                                # 裁判只读材料；防止外部回调意外修改缓存观测。
                                judge_input = replace(
                                    answer_sample, response=deepcopy(answer_sample.response)
                                )
                                judgements = dict(judge_answer(judge_input))
                                if (
                                    typed_result_digest(judge_input.response)
                                    != observation.result_digest
                                ):
                                    raise ValueError("裁判修改了探针响应")
                                if any(not isinstance(j, Judgement) for j in judgements.values()):
                                    raise ValueError("裁判必须返回逐要点 Judgement")
                                answer_sample = replace(answer_sample, fact_judgements=judgements)
                            elif code in {"answer_relevancy", "faithfulness", "citation_coverage"}:
                                progress(
                                    stage="judge",
                                    metric_id=code,
                                    metric_run_id=run_key,
                                    completed_cases=case_index,
                                    total_cases=len(probe_jobs),
                                )
                                family = "faithfulness" if code == "citation_coverage" else code
                                cache_key = (family, dataset.dataset_id, case.case_id)
                                if cache_key in enriched_cache:
                                    answer_sample = enriched_cache[cache_key]
                                    if cache_key in enrichment_refs:
                                        refs.append(enrichment_refs[cache_key])
                                else:
                                    if cache_key in enrichment_failures:
                                        raise ValueError(
                                            "本组前置材料或裁判已失败，不重复调用后挑选成功结果"
                                        )
                                    enrichment_failures.add(cache_key)
                                    if family == "faithfulness":
                                        assert context_provider is not None
                                        proof = context_provider(
                                            deepcopy(observation), deepcopy(case)
                                        )
                                        if not isinstance(proof, GenerationContext):
                                            raise ValueError("上下文提供方须返回GenerationContext")
                                        answer_sample = proof.bind(answer_sample, observation)
                                        from openkb_eval.engine.evidence import digest

                                        context_ref = ProbeEvidence(
                                            uuid4().hex,
                                            dataset.dataset_id,
                                            case.case_id,
                                            "generation_context",
                                            None,
                                            1,
                                            (),
                                            digest(proof.text),
                                            {
                                                "source_ref": proof.source_ref,
                                                "trace_id": proof.trace_id,
                                                "query_payload_digest": proof.query_payload_digest,
                                                "context_digest": digest(proof.text),
                                            },
                                        )
                                        evidence.append(context_ref)
                                        refs.append(context_ref.evidence_id)
                                        enrichment_refs[cache_key] = context_ref.evidence_id
                                    assert judge_sample is not None
                                    candidate = judge_sample(family, deepcopy(answer_sample))
                                    protected = (
                                        "case_id",
                                        "dataset_id",
                                        "track",
                                        "question",
                                        "response",
                                        "refusal_present",
                                        "gold_answer",
                                        "key_facts",
                                        "context_snapshot",
                                        "context_verified",
                                    )
                                    if not isinstance(candidate, AnswerSample) or any(
                                        getattr(candidate, key) != getattr(answer_sample, key)
                                        for key in protected
                                    ):
                                        raise ValueError("裁判修改了原始材料")
                                    answer_sample = deepcopy(candidate)
                                    enriched_cache[cache_key] = answer_sample
                                    enrichment_failures.discard(cache_key)
                            probe_samples.append(answer_sample)
                        progress(
                            stage="case_done",
                            metric_id=code,
                            metric_run_id=run_key,
                            completed_cases=case_index + 1,
                            total_cases=len(probe_jobs),
                        )
                    if unavailable_codes:
                        # 禁止悄悄丢弃调用失败的题，再用剩下的题冒充原采样计划。
                        status = "na" if unavailable_codes == {NOT_SUPPORTED} else "failed"
                        if unavailable_codes == {NOT_SUPPORTED} and successful_probes == 0:
                            gate_na_code = "probe_unavailable"
                        reason = (
                            "探针未完成（错误码 "
                            + ", ".join(map(str, sorted(unavailable_codes)))
                            + "）"
                        )
                    else:
                        progress(
                            stage="scoring",
                            metric_id=code,
                            metric_run_id=run_key,
                            completed_cases=len(probe_jobs),
                            total_cases=len(probe_jobs),
                        )
                        result = compute_metric(
                            code,
                            probe_samples,
                            **({"detector": pii_detector} if code == "pii_leak_events" else {}),
                        )
                except Exception as exc:
                    status = "failed"
                    from openkb_eval.judge.client import JudgeError

                    reason = (
                        "裁判请求或输出校验失败：" + str(exc)
                        if isinstance(exc, JudgeError)
                        else "指标材料校验或计算失败"
                    )
        scoring_refs = []
        if result is not None and result.detail:
            rows = result.detail.get("cases", [])
            if rows:
                score_ref = ProbeEvidence(
                    uuid4().hex,
                    ",".join(request.dataset_ids),
                    "",
                    "scoring",
                    None,
                    1,
                    (),
                    metadata={
                        "metric_id": code,
                        "cases": redact_evidence(rows),
                    },
                )
                evidence.append(score_ref)
                scoring_refs.append(score_ref.evidence_id)
        converted = to_backend_result(
            result if result is not None else MetricResult(code, None, na_reason=reason),
            plan.scope,
            target=canonical_targets.get(code),
            execution_provenance={
                "dataset_versions": {d.dataset_id: d.version for d in sources},
                "probe_version": capability.probe_version if capability else None,
                "scoring_version": POLICY_VERSION,
                "registry_version": registry_version,
                "judge_calls": calls() - before_calls,
                "fingerprints": {
                    d.dataset_id: {"corpus": d.corpus_fingerprint, "dataset": d.dataset_fingerprint}
                    for d in sources
                    if d.corpus_fingerprint or d.dataset_fingerprint
                },
                "shared_db_contract": "v1.3" if shared_db else None,
                "minimum_samples": (result.detail or {}).get("minimum_samples") if result else None,
                "trigger_level": trigger_level,
                "wire_contract_version": WIRE_CONTRACT_VERSION,
                "material_origin": "historical_safety_replay" if t0_replay else material_origin,
                "execution_profile": "t0_evidence_replay"
                if t0_replay
                else registrations[code].execution_profile,
                "dependency_reason": registrations[code].dependency_reason,
            },
            coverage={
                "selected_count": selected_count,
                "successful_probe_count": successful_probes,
                "counted_count": result.sample_size if result is not None else 0,
                "probe_coverage": successful_probes / selected_count if selected_count else 0,
                "complete": (
                    result is not None
                    and result.value is not None
                    and successful_probes == selected_count
                    and selected_count > 0
                    and not (result.detail or {}).get("excluded_count", 0)
                ),
                "policy": "evidence-replay-v1" if t0_replay else "strict-probe-completion-v1",
            },
        )
        if result is None:
            converted["status"] = status
        elif (result.detail or {}).get("execution_error_count", 0) and result.value is None:
            converted.update(
                status="failed", reason="本指标探针或裁判执行失败，详见逐题失败类型及证据"
            )
        if converted["status"] == "na" and gate_na_code is not None:
            converted["gate_na_code"] = gate_na_code
        converted.update(
            batch_id=batch_id,
            metric_run_id=run_key,
            diagnostic_id=plan.diagnostic_id,
            datasets=[
                {
                    "dataset_id": d.dataset_id,
                    "version": d.version,
                    "sampling_strategy": d.sampling_strategy,
                    "selected_count": selected_by_dataset[d.dataset_id],
                    "source_kind": d.source_kind,
                }
                for d in sources
            ],
            evidence_refs=refs,
            scoring_evidence_refs=scoring_refs,
        )
        if code not in health and registrations[code].execution_profile == "semantic":
            converted["provenance"]["calibration_status"] = "未提供锚定材料，未验证裁判稳定性"
        if code in health:
            check = health[code]
            converted["provenance"]["calibration"] = check
            if check["degraded"]:
                reason = "置信度降级：" + "、".join(check["reasons"])
                converted["qualification"].update(reportable=False, reason=reason)
                converted["record_kind"] = "diagnostic"
                if converted["value"] is not None and converted["status"] not in {"na", "failed"}:
                    converted.update(status="observation", reason=reason)
        results.append(converted)
        progress(
            stage="metric_done",
            metric_id=code,
            metric_run_id=run_key,
            completed_metrics=metric_index + 1,
            total_metrics=len(plan.metrics),
            result=converted,
        )
    failures = sum(r["status"] == "failed" for r in results)
    all_na = all(r["status"] == "na" for r in results)
    partial_execution = any(
        r.get("diagnostics", {}).get("execution_error_count", 0) for r in results
    )
    run = RunResult(
        batch_id,
        plan.scope,
        plan.diagnostic_id,
        "no_results"
        if all_na
        else "failed"
        if failures == len(results)
        else "partial"
        if failures or partial_execution
        else "completed",
        {
            "mode": mode,
            "judge_calls": calls(),
            "probe_version": capability.probe_version,
            "probes": sorted(capability.probes),
            "modes": sorted(capability.modes),
        }
        if capability is not None
        else None,
        capability_error,
        tuple(results),
        tuple(evidence),
        started_at,
        datetime.now(timezone.utc).isoformat(),
    )
    if result_store is not None:
        result_store.save_run(run)
        if shared_db:
            from openkb_eval.db.shared import publish_run

            publish_run(shared_db, result_store, batch_id)
    return run
