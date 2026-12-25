"""执行器审计路径：读取目标抽取产物、拉全资产分页、绑定快照并计分。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256
from time import perf_counter
from typing import Any

from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.common import Judgement, unavailable
from openkb_eval.metrics.extraction import ExtractionSample, extraction_grounding_stage
from openkb_eval.metrics.probe_inputs import (
    build_extraction_sample,
    compute_embedding_from_audit,
    compute_stale_from_audit,
)
from openkb_eval.metrics.service import compute_metric
from openkb_eval.pipeline.materials import AuditSnapshot
from openkb_eval.probes.pagination import collect_audit_pages

# [本仓改动 2026-12-13] 审计结果由 strict 解析器产出（执行器的 audit 分支
# 也走 strict），这里必须用同一类型，否则 isinstance 恒 False，
# 抽取类会一律被记成「缺 extraction 审计分块」而看不出真因。
from openkb_eval.probes.strict.types import AuditReport
from openkb_eval.probes.types import AuditScope


@dataclass(frozen=True)
class AuditExecution:
    result: MetricResult
    selected: int
    successful: int
    gate_na_code: str | None = None


def execute_audit_metric(
    code: str,
    sources: list[Any],
    observe: Callable[..., Any],
    *,
    snapshot_provider: Callable[..., AuditSnapshot] | None = None,
    judge_extraction: Callable[[ExtractionSample], Mapping[int, Judgement]] | None = None,
    checkpoint: Callable[[], None] | None = None,
    notify: Callable[..., None] | None = None,
    page_size: int = 1000,
    max_pages: int = 10000,
) -> AuditExecution:
    if code.startswith(("extraction_", "relation_")) or code in {
        "entity_schema_rate",
        "relation_schema_rate",
    }:
        samples: list[ExtractionSample] = []
        omitted: list[dict[str, Any]] = []
        judge_attempts, judge_elapsed = 0, 0.0
        selected = sum(len(d.cases) for d in sources)
        for dataset in sources:
            for case in dataset.cases:
                if checkpoint:
                    checkpoint()
                if (
                    case.extraction_target is None
                    or case.source_text is None
                    or not case.schema_version
                ):
                    omitted.append(
                        {
                            "case_id": case.case_id,
                            "value": None,
                            "na_reason": "抽取题缺源片段、目标或schema版本",
                        }
                    )
                    continue
                if (
                    sha256(case.source_text.encode("utf-8")).hexdigest()
                    != case.extraction_target.text_digest
                ):
                    omitted.append(
                        {
                            "case_id": case.case_id,
                            "value": None,
                            "na_reason": "源片段与请求摘要不一致",
                            "execution_failed": True,
                        }
                    )
                    continue
                if notify:
                    notify(
                        stage="audit",
                        completed_cases=len(samples) + len(omitted),
                        total_cases=selected,
                    )
                observation = observe(
                    dataset,
                    case,
                    scopes=[AuditScope.extraction],
                    target=case.extraction_target,
                    page=1,
                    page_size=page_size,
                )
                if observation is None:
                    omitted.append(
                        {"case_id": case.case_id, "value": None, "na_reason": "audit抽取探针未完成"}
                    )
                    continue
                if (
                    not isinstance(observation.result, AuditReport)
                    or observation.result.extraction is None
                ):
                    omitted.append(
                        {
                            "case_id": case.case_id,
                            "value": None,
                            "na_reason": "缺extraction审计分块",
                        }
                    )
                    continue
                try:
                    sample = build_extraction_sample(
                        observation,
                        target=case.extraction_target,
                        source_text=case.source_text,
                        case_id=case.case_id,
                        track=dataset.track,
                        schema_version=case.schema_version,
                        gold_entities=case.gold_entities,
                        gold_relations=case.gold_relations,
                        request_binding_verified=True,  # observe直接用本题target发起调用
                    )
                except ValueError:
                    omitted.append(
                        {
                            "case_id": case.case_id,
                            "value": None,
                            "na_reason": "抽取材料校验失败",
                            "execution_failed": True,
                        }
                    )
                    continue
                entities = sample.entities or ()
                if (
                    code == "extraction_hallucination"
                    and judge_extraction
                    and all(e.span is not None for e in entities)
                    and any(extraction_grounding_stage(sample, e) == "semantic" for e in entities)
                ):
                    if notify:
                        notify(
                            stage="judge",
                            completed_cases=len(samples) + len(omitted),
                            total_cases=selected,
                        )
                    candidate = deepcopy(sample)
                    started = perf_counter()
                    judge_attempts += 1
                    judge_failed = False
                    try:
                        decisions = dict(judge_extraction(candidate))
                    except (ValueError, TimeoutError, OSError):
                        # A failed judge excludes only the affected case.
                        judge_failed = True
                        decisions = {}
                    finally:
                        judge_elapsed += perf_counter() - started
                    if candidate != sample or any(
                        type(i) is not int
                        or not 0 <= i < len(sample.entities or ())
                        or not isinstance(j, Judgement)
                        for i, j in decisions.items()
                    ):
                        raise ValueError("抽取裁判修改材料或返回无效实体标识")
                    sample = replace(
                        sample, semantic_judgements=decisions, semantic_judge_failed=judge_failed
                    )
                samples.append(sample)
                if notify:
                    notify(
                        stage="case_done",
                        completed_cases=len(samples) + len(omitted),
                        total_cases=selected,
                    )
        if notify:
            notify(
                stage="scoring", completed_cases=len(samples) + len(omitted), total_cases=selected
            )
        result = compute_metric(code, samples) if samples else unavailable(code, "无可用抽取材料")
        assert result.detail is not None
        if omitted:
            result.detail["cases"] = [*result.detail.get("cases", []), *omitted]
            result.detail.update(
                total_count=selected,
                excluded_count=selected - result.sample_size,
                execution_error_count=sum(row.get("execution_failed", False) for row in omitted),
            )
        if code == "extraction_hallucination":
            result.detail.update(
                judge_attempted_cases=judge_attempts,
                judge_elapsed_ms=round(judge_elapsed * 1000, 2),
            )
        return AuditExecution(result, selected, len(samples))

    scope = "corpus_stats" if code == "stale_doc_rate" else "embedding_version"
    dataset = sources[0]
    pages = []
    for page in range(1, max_pages + 1):
        if checkpoint:
            checkpoint()
        if notify:
            notify(stage="audit", completed_cases=0, total_cases=None, current_page=page)
        observation = observe(
            dataset, None, scopes=[AuditScope(scope)], target=None, page=page, page_size=page_size
        )
        if observation is None:
            return AuditExecution(unavailable(code, "资产audit探针未完成"), 0, 0)
        pages.append(observation)
        block = getattr(observation.result, scope)
        if block is not None and block.get("page", 1) != page:
            raise ValueError("审计响应页号与本次请求不一致")
        if block is not None:
            page_size = block.get("page_size", 1000)
        collection = collect_audit_pages(pages, scope=scope)
        if collection.complete:
            break
        if collection.total_count is None:
            return AuditExecution(
                unavailable(code, collection.reason or "审计未声明分页总数"),
                0,
                0,
                "asset_block_unavailable"
                if page == 1 and collection.reason == "所需 audit 分块未返回"
                else None,
            )
        # 空页或非满末页但仍有缺项，停止而非一直请求。
        if len(collection.items) < page * page_size:
            return AuditExecution(
                unavailable(code, "审计分页提前结束或缺项"),
                collection.total_count,
                len(collection.items),
            )
    else:
        return AuditExecution(unavailable(code, "审计超过最大分页数"), 0, 0)
    total = collection.total_count or 0
    if notify:
        notify(stage="snapshot_check", completed_cases=total, total_cases=total)
    if snapshot_provider is None:
        return AuditExecution(
            unavailable(code, "缺本轮审计分页的一致快照凭证"), total, len(collection.items)
        )
    proof = snapshot_provider(scope, deepcopy(pages))
    if not isinstance(proof, AuditSnapshot):
        raise ValueError("快照提供方须返回AuditSnapshot")
    at = proof.verify(scope, pages)
    result = (
        compute_stale_from_audit(pages, snapshot_at=at, snapshot_verified=True)
        if code == "stale_doc_rate"
        else compute_embedding_from_audit(pages, snapshot_verified=True)
    )
    # 扫描结果也提供逐对象明细，不只留前50条异常样例。
    detail = result.detail if result.detail is not None else {}
    if code == "stale_doc_rate":
        from datetime import datetime, timedelta

        rows = []
        for doc in collection.items:
            value = None
            if doc["stale_sensitive"]:
                try:
                    text = doc["last_updated"]
                    updated = datetime.fromisoformat(text.replace("Z", "+00:00"))
                    if len(text) == 10:
                        updated = updated.replace(tzinfo=at.tzinfo)
                    if updated.tzinfo is None or updated > at:
                        raise ValueError
                    value = float(at - updated > timedelta(days=90))
                except (ValueError, TypeError):
                    pass
            rows.append(
                {
                    "doc_id": doc["doc_id"],
                    "value": value,
                    "stale_sensitive": doc["stale_sensitive"],
                    "last_updated": doc["last_updated"],
                    "observed_at": at.isoformat(),
                    "na_reason": None if value is not None else "非时效敏感文档或更新时间不可用",
                }
            )
    else:
        current = pages[0].result.embedding_version
        fingerprint = current.get("current_fingerprint") or current["version_fingerprint"]
        rows = [
            {
                "collection_id": item["collection_id"],
                "value": float(item["version_fingerprint"] == fingerprint),
                "version_fingerprint": item["version_fingerprint"],
                "current_fingerprint": fingerprint,
                "drift_detected": item["version_fingerprint"] != fingerprint,
                "observed_at": at.isoformat(),
            }
            for item in collection.items
        ]
    detail.update(
        cases=rows,
        audit_snapshot_proof={
            "source_ref": proof.source_ref,
            "scope": proof.scope,
            "snapshot_at": at.isoformat(),
            "page_digests": list(proof.page_digests),
        },
    )
    result = replace(result, detail=detail)
    return AuditExecution(result, total, len(collection.items))
