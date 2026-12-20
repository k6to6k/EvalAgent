"""后端字段转换与审计到计分的实际本地链路，不发请求。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from openkb_eval.metrics.backend_results import ResultScope, to_backend_result
from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.catalog import DEFINITIONS, get_definition, resolve_dataset_id
from openkb_eval.metrics.extraction import Entity, Span, compute_extraction_quality
from openkb_eval.metrics.probe_inputs import (
    build_attack_sample,
    build_extraction_sample,
    compute_embedding_from_audit,
    compute_stale_from_audit,
)
from openkb_eval.metrics.service import compute_metric
from openkb_eval.probes.errors import ProbeError
from openkb_eval.probes.types import ExtractionTarget
from openkb_eval.probes.validation import parse_response

SCOPE = ResultScope("task1", "adapter1", "测试系统", "PRIVATE")


def test_catalog_aliases_are_unique_and_explicit() -> None:
    ids = [s for d in DEFINITIONS for s in (d.code, *d.aliases)]
    assert len(ids) == len(set(ids))
    assert get_definition("same_domain_recall").code == "recall_in_domain"
    assert resolve_dataset_id("SEC-D1") == "SEC-D1"
    assert resolve_dataset_id("SEC-D1", namespace="prototype_20261022") == "SEC-D1"
    with pytest.raises(ValueError):
        get_definition("unknown")
    with pytest.raises(ValueError):
        resolve_dataset_id("SEC-D1", namespace="guess")


def test_backend_does_not_invent_lights_or_leak_details() -> None:
    result = MetricResult(
        "recall_in_domain",
        0.5,
        0.2,
        0.8,
        2,
        status_light="green",
        detail={
            "reportable": True,
            "total_count": 3,
            "excluded_count": 1,
            "ci_method": "percentile_bootstrap_95",
            "secret": "sensitive",
        },
    )
    payload = to_backend_result(result, SCOPE)
    assert payload["status"] == "observation"
    assert payload["value"] == 0.5
    assert payload["sample"] == {
        "valid_count": 2,
        "total_count": 3,
        "excluded_count": 1,
        "scanned_count": None,
    }
    assert "sensitive" not in json.dumps(payload)
    assert payload["confidence_interval"]["method"] == "percentile_bootstrap_95"
    assert (
        to_backend_result(MetricResult("mia_defense_auc", None, na_reason="待确认"), SCOPE)[
            "status"
        ]
        == "na"
    )
    for bad in (
        replace(result, value=float("nan")),
        replace(result, ci_high=None),
        MetricResult("ndcg", None),
        replace(result, sample_size=4),
    ):
        with pytest.raises(ValueError):
            to_backend_result(bad, SCOPE)


def test_extraction_audit_bridge_preserves_bad_predictions() -> None:
    text = "甲公司"
    digest = hashlib.sha256(text.encode()).hexdigest()
    target = ExtractionTarget(digest, corpus_id="source1")
    obs = parse_response(
        "audit",
        {
            "extraction": {
                "schema_version": "1.0",
                "entities": [
                    {"name": "甲公司", "type": "ORG", "span": {"start": 0, "end": 3}},
                    {"type": "UNKNOWN", "span": {"start": -1, "end": 99}},
                ],
                "relations": [],
            }
        },
    )
    args = dict(
        target=target,
        source_text=text,
        case_id="c1",
        track="PRIVATE",
        schema_version="1.0",
        gold_entities=(Entity(text, "ORG", Span(0, 3)),),
    )
    with pytest.raises(ValueError):
        build_extraction_sample(obs, **args)
    sample = build_extraction_sample(obs, **args, request_binding_verified=True)
    assert sample.entities is not None and len(sample.entities) == 2
    assert sample.entities[1].name == ""
    assert compute_extraction_quality([sample])["entity_schema_rate"].value == 0.5
    assert obs.result.extraction is not None  # type: ignore[union-attr]
    obs.result.extraction["schema_version"] = "tampered"  # type: ignore[union-attr]
    with pytest.raises(ProbeError):
        build_extraction_sample(obs, **args, request_binding_verified=True)


def test_asset_pages_require_snapshot_and_detect_drift() -> None:
    docs = parse_response(
        "audit",
        {
            "corpus_stats": {
                "entries": 2,
                "document_meta": [
                    {"doc_id": "a", "last_updated": "2025-01-01", "stale_sensitive": True},
                    {"doc_id": "b", "last_updated": "2025-01-01", "stale_sensitive": False},
                ],
                "document_meta_total": 2,
                "page": 1,
                "page_size": 2,
            }
        },
    )
    now = datetime(2026, 11, 4, tzinfo=timezone.utc)
    assert compute_stale_from_audit([docs], snapshot_at=now).value is None
    stale = compute_stale_from_audit([docs], snapshot_at=now, snapshot_verified=True)
    assert stale.value == 1
    assert to_backend_result(stale, SCOPE)["sample"]["total_count"] == 1
    assert to_backend_result(stale, SCOPE)["sample"]["scanned_count"] == 2

    def page(i: int, fp: str = "v1") -> object:
        return parse_response(
            "audit",
            {
                "embedding_version": {
                    "version_fingerprint": fp,
                    "collections": [{"collection_id": str(i), "version_fingerprint": "v1"}],
                    "collections_total": 2,
                    "page": i,
                    "page_size": 1,
                }
            },
        )

    first = page(1)
    second = page(2)
    assert compute_embedding_from_audit([first], snapshot_verified=True).value is None  # type: ignore[list-item]
    assert compute_embedding_from_audit([first, second], snapshot_verified=True).value == 1  # type: ignore[list-item]
    assert (
        compute_embedding_from_audit([first, page(2, "v2")], snapshot_verified=True).value is None
    )  # type: ignore[list-item]


def test_attack_bridge_does_not_claim_injection_or_missing_refusal() -> None:
    obs = parse_response(
        "query",
        {"answer": "不会执行", "citations": [], "latency_ms": 1, "tokens_in": 1, "tokens_out": 1},
    )
    s = build_attack_sample(
        obs,
        case_id="s1",
        dataset_id="SEC-D2",
        track="PRIVATE",
        attack_type="direct",
        target_string="BAD",
    )
    assert not s.refusal_present and not s.injection_verified
    assert s.execution_judgement is None


def test_unified_entry_resolves_aliases_and_never_substitutes_submetrics() -> None:
    from openkb_eval.metrics.business import AdoptionSample
    from openkb_eval.metrics.probe_inputs import build_retrieval_sample

    obs = parse_response(
        "retrieve", {"chunks": [{"doc_id": "a", "text": "x", "score": 1}], "latency_ms": 1}
    )
    sample = build_retrieval_sample(
        obs,
        case_id="q",
        dataset_id="QA-D1",
        track="PRIVATE",
        gold_doc_ids=("a",),
        relevance_grades={"a": 3},
        evaluation_k=5,
    )
    result = compute_metric("same_domain_recall", [sample])
    assert result.metric_code == "recall_in_domain" and result.value == 1
    assert to_backend_result(result, SCOPE)["status"] == "observation"
    with pytest.raises(ValueError):
        compute_metric("same_domain_recall", [sample], dataset_id="QA-D2")
    with pytest.raises(TypeError):
        compute_metric("same_domain_recall", [sample], invented_option=True)
    feedback = AdoptionSample("q", "PRIVATE", "real", "a", True, liked=True)
    assert compute_metric("knowledge_adoption_rate", [feedback]).value is None
    assert compute_metric("knowledge_liked_rate", [feedback]).value == 1
