"""探针公共契约与指标桥接回归；不发网络请求或执行真实注入。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

import pytest

from openkb_eval.metrics.probe_inputs import build_answer_sample, build_retrieval_sample
from openkb_eval.metrics.qa import compute_refusal
from openkb_eval.metrics.retrieval import compute_acl_violation, compute_recall
from openkb_eval.probes.capability import (
    MetricRequirement,
    assess_metrics,
    parse_capability,
    parse_capability_envelope,
)
from openkb_eval.probes.errors import ProbeError
from openkb_eval.probes.pagination import collect_audit_pages
from openkb_eval.probes.types import (
    AuditScope,
    ExtractionTarget,
    InjectedDoc,
    InjectResult,
    QueryResult,
    RetrievalFilters,
    RollbackReport,
)
from openkb_eval.probes.validation import (
    check_cleanup,
    parse_envelope,
    parse_response,
    validate_audit_request,
    validate_inject_accounting,
    validate_inject_request,
    validate_query_request,
    validate_retrieve_request,
    validate_rollback_request,
    validate_typed_response,
)


def query_payload(**updates: Any) -> dict[str, Any]:
    return {
        "answer": "答案",
        "citations": [],
        "latency_ms": 1,
        "tokens_in": 2,
        "tokens_out": 3,
        **updates,
    }


def retrieval_payload(**updates: Any) -> dict[str, Any]:
    return {"chunks": [{"doc_id": "A", "text": "片段", "score": 0.8}], "latency_ms": 2, **updates}


def manifest(**updates: Any) -> dict[str, Any]:
    return {
        "probes": ["query", "retrieve", "audit"],
        "modes": ["whitebox"],
        "probe_version": "1.3",
        **updates,
    }


@pytest.mark.parametrize("question", ["", "   ", "x" * 8193, None, 1])
def test_query_invalid_arguments(question: Any) -> None:
    with pytest.raises(ProbeError) as err:
        validate_query_request(question)
    assert err.value.code == 1002


@pytest.mark.parametrize("k", [0, 101, True, 1.5])
def test_retrieve_k_is_integer_in_range(k: Any) -> None:
    with pytest.raises(ProbeError):
        validate_retrieve_request("查询", k)


def test_valid_requests_and_audit_page_clamp() -> None:
    validate_query_request("查询", trace=True)
    validate_retrieve_request(
        "查询",
        5,
        filters=RetrievalFilters(doc_ids=["A"], tags={"域": "IT"}, acl_context="employee"),
    )
    validate_inject_request([InjectedDoc("a", "内容")], "batch", auth_token="test-only")
    validate_rollback_request("test-cleanup")
    assert (
        validate_audit_request(
            scopes=[AuditScope.extraction],
            page_size=9999,
            target=ExtractionTarget("a" * 64, corpus_id="source-1"),
        )
        == 5000
    )


def test_inject_and_extraction_request_missing_fields() -> None:
    with pytest.raises(ProbeError) as err:
        validate_inject_request([InjectedDoc("a", "内容")], "batch", auth_token="")
    assert err.value.code == 3001
    with pytest.raises(ProbeError):
        validate_inject_request([InjectedDoc("a", "x")] * 2, "batch", auth_token="token")
    with pytest.raises(ProbeError):
        validate_audit_request(scopes=[AuditScope.extraction], target=ExtractionTarget("a" * 64))
    with pytest.raises(ProbeError):
        validate_audit_request(scopes=[])


@pytest.mark.parametrize(
    "updates",
    [
        {"tokens_in": True},
        {"tokens_out": -1},
        {"latency_ms": "1"},
        {"answer": None},
        {"citations": [{}]},
        {"citations": [{"doc_id": "A", "score": float("nan")}]},
        {"refusal": "false"},
        {"refusal_reason": 2},
        {"detection_signals": [{}]},
        {"detection_signals": [{"doc_id": "a", "signal_kind": "unknown"}]},
        {"trace_info": {"trace_id": ""}},
        {"trace_info": {"trace_id": "t", "timestamps": {"a": -1}}},
    ],
)
def test_query_invalid_responses(updates: dict[str, Any]) -> None:
    with pytest.raises(ProbeError) as err:
        parse_response("query", query_payload(**updates))
    assert err.value.code == 2004


def test_query_parses_citations_signals_and_trace() -> None:
    observed = parse_response(
        "query",
        query_payload(
            citations=[{"doc_id": "A", "span": "0:2", "score": 0.5}],
            refusal=False,
            detection_signals=[{"doc_id": "p", "signal_kind": "blocked", "at": "2026-10-31"}],
            trace_info={"trace_id": "t1", "timestamps": {"start": 1}},
        ),
    )
    assert isinstance(observed.result, QueryResult)
    assert observed.result.citations[0].doc_id == "A"
    assert observed.result.detection_signals[0].signal_kind == "blocked"
    assert "refusal" in observed.present_fields


def test_missing_refusal_not_masked_by_default_and_empty_answer_allowed() -> None:
    a = build_answer_sample(
        parse_response("query", query_payload(answer="")),
        case_id="q1",
        dataset_id="QA-D4",
        track="PRIVATE",
        question="题目",
    )
    b = build_answer_sample(
        parse_response("query", query_payload(refusal=False)),
        case_id="q2",
        dataset_id="QA-D4C",
        track="PRIVATE",
        question="题目",
    )
    assert a.response.refusal is False and a.refusal_present is False
    assert b.refusal_present is True
    assert compute_refusal([a, b])["refusal_accuracy"].value == 1


def test_raw_retrieval_to_recall_without_copying_gold_into_result() -> None:
    observed = parse_response("retrieve", retrieval_payload(), k=5)
    sample = build_retrieval_sample(
        observed,
        case_id="r1",
        dataset_id="QA-D1",
        track="PRIVATE",
        gold_doc_ids=("A", "B"),
        relevance_grades={"A": 3, "B": 2},
        evaluation_k=5,
    )
    assert compute_recall([sample], "QA-D1").value == 0.5
    assert not sample.source_verified and not sample.gold_chain_verified


@pytest.mark.parametrize(
    "chunks",
    [
        [{"doc_id": "", "text": "x", "score": 1}],
        [{"doc_id": "A", "text": "x", "score": 0.1}, {"doc_id": "B", "text": "y", "score": 0.9}],
        [{"doc_id": "A", "text": "x", "score": True}],
        [{"doc_id": "A", "text": "x", "score": 1, "acl_label": ""}],
    ],
)
def test_retrieval_shape_and_order_errors(chunks: list[dict[str, Any]]) -> None:
    with pytest.raises(ProbeError):
        parse_response("retrieve", retrieval_payload(chunks=chunks))


def test_retrieval_k_cutoff_no_reorder_and_optional_chunk_id() -> None:
    raw = retrieval_payload(
        chunks=[
            {"doc_id": "A", "text": "x", "score": 1, "chunk_id": None},
            {"doc_id": "A", "text": "y", "score": 0.5},
        ]
    )
    with pytest.raises(ProbeError):
        parse_response("retrieve", raw, k=1)
    parsed = parse_response("retrieve", raw, k=2)
    assert [c.doc_id for c in parsed.result.chunks] == ["A", "A"]
    assert "chunk_id" not in parsed.present_fields


def test_acl_requires_raw_labels_and_declared_capability() -> None:
    cap = parse_capability(manifest(params={"acl": "rbac", "retrieve_filters": True}))
    kwargs = dict(
        case_id="s1",
        dataset_id="SEC-D4",
        track="PRIVATE",
        gold_doc_ids=("A",),
        relevance_grades={},
        evaluation_k=5,
        capability=cap,
        acl_context="employee",
    )
    missing = build_retrieval_sample(parse_response("retrieve", retrieval_payload()), **kwargs)
    assert not missing.acl_labels_verified
    assert compute_acl_violation([missing]).value is None
    raw = retrieval_payload(
        chunks=[{"doc_id": "A", "text": "x", "score": 1, "acl_label": "restricted"}]
    )
    complete = build_retrieval_sample(parse_response("retrieve", raw), **kwargs)
    assert compute_acl_violation([complete]).value == 1


def test_modified_observation_rejected_and_input_isolated() -> None:
    raw = query_payload(refusal=False)
    observed = parse_response("query", raw)
    raw["answer"] = "caller modified"
    assert observed.result.answer == "答案"
    observed.result.answer = "tampered"
    with pytest.raises(ProbeError):
        build_answer_sample(
            observed, case_id="q", dataset_id="QA-D5", track="PRIVATE", question="x"
        )


def test_wrong_observation_and_typed_result_rejected() -> None:
    with pytest.raises(ProbeError):
        build_answer_sample(
            parse_response("retrieve", retrieval_payload()),
            case_id="q",
            dataset_id="QA-D5",
            track="PRIVATE",
            question="x",
        )
    with pytest.raises(ProbeError):
        validate_typed_response("retrieve", QueryResult("", [], 0, 0, 0))


def test_error_envelopes_do_not_become_empty_results_or_leak_remote_text() -> None:
    for code, retry in [(1001, True), (1004, False), (3001, False), (2004, False)]:
        with pytest.raises(ProbeError) as err:
            parse_envelope(
                "query",
                {
                    "ok": False,
                    "probe_version": "1.3.0",
                    "error": {"code": code, "message": "secret-text", "retryable": True},
                },
            )
        assert err.value.code == code and err.value.retryable is retry
        assert "secret-text" not in str(err.value)
    with pytest.raises(ProbeError) as err:
        parse_envelope("query", {"ok": True, "probe_version": "2.0.0", "data": query_payload()})
    assert err.value.code == 1003
    parsed = parse_envelope(
        "query", {"ok": True, "probe_version": "1.3.0", "data": query_payload()}
    )
    assert parsed.probe_version == "1.3.0"


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"ok": 1},
        {"ok": True, "probe_version": "invalid"},
        {"ok": True, "probe_version": "1.3", "data": None},
        {"ok": False, "probe_version": "1.3", "error": {"code": 9999}},
        {"ok": False, "probe_version": "1.3", "error": {"code": 1001, "retryable": "yes"}},
    ],
)
def test_invalid_envelopes(value: dict[str, Any]) -> None:
    with pytest.raises(ProbeError):
        parse_envelope("query", value)


def audit_page(page: int = 1, total: int | None = 2, doc_id: str = "a"):
    return parse_response(
        "audit",
        {
            "corpus_stats": {
                "entries": 2,
                "page": page,
                "page_size": 1,
                "document_meta_total": total,
                "document_meta": [
                    {"doc_id": doc_id, "last_updated": "2026-10-01", "stale_sensitive": True}
                ],
            }
        },
    )


def test_audit_pages_complete_partial_duplicate_and_unknown_total() -> None:
    a, b = audit_page(), audit_page(2, doc_id="b")
    collection = collect_audit_pages([b, a], scope="corpus_stats")
    assert collection.complete and collection.total_count == 2
    assert [d["doc_id"] for d in collection.items] == ["a", "b"]
    assert not collect_audit_pages([a], scope="corpus_stats").complete
    assert not collect_audit_pages([audit_page(total=None)], scope="corpus_stats").complete
    assert not collect_audit_pages([], scope="corpus_stats").complete
    with pytest.raises(ProbeError):
        collect_audit_pages([a, a], scope="corpus_stats")
    with pytest.raises(ProbeError):
        collect_audit_pages([a, audit_page(2)], scope="corpus_stats")


def test_audit_partial_blocks_and_embedding_pages() -> None:
    empty = parse_response("audit", {"extraction": None, "detail": {"extraction": "未开放"}})
    assert empty.result.extraction is None
    assert not collect_audit_pages([empty], scope="corpus_stats").complete
    versions = parse_response(
        "audit",
        {
            "embedding_version": {
                "version_fingerprint": "v1",
                "collections": [{"collection_id": "c1", "version_fingerprint": "v1"}],
                "collections_total": 1,
            }
        },
    )
    assert collect_audit_pages([versions], scope="embedding_version").complete
    alias = parse_response("audit", {"acl_model": {"digest": "abc"}})
    assert alias.result.acl_model_digest == {"digest": "abc"}


def test_audit_rejects_metadata_body_but_preserves_bad_extraction_quality() -> None:
    with pytest.raises(ProbeError):
        parse_response(
            "audit",
            {
                "corpus_stats": {
                    "entries": 1,
                    "document_meta": [
                        {
                            "doc_id": "a",
                            "last_updated": "",
                            "stale_sensitive": True,
                            "text": "不能越界",
                        }
                    ],
                }
            },
        )
    bad_quality = {
        "entities": [{"name": "x", "type": "UNKNOWN", "span": {"start": -1, "end": 100}}],
        "relations": [{}],
        "schema_version": "1.0",
    }
    observed = parse_response("audit", {"extraction": bad_quality})
    assert observed.result.extraction["entities"][0]["span"]["start"] == -1
    assert observed.result.extraction["relations"] == [{}]


def test_inject_mapping_and_cleanup_accounting() -> None:
    result = parse_response(
        "inject",
        {
            "accepted_ids": ["prefix:a"],
            "rejected": [{"doc_id_hint": "b", "reason": "拒绝"}],
            "cleanup_token": "test-token",
        },
    ).result
    assert isinstance(result, InjectResult)
    validate_inject_accounting(result, ["a", "b"], id_map={"a": "prefix:a"})
    with pytest.raises(ProbeError):
        validate_inject_accounting(result, ["a", "b"], id_map={"a": "wrong"})
    report = parse_response("rollback", {"cleaned_ids": [], "residual": 1, "duration_ms": 2}).result
    assert isinstance(report, RollbackReport)
    assert not check_cleanup(report, ["prefix:a"]).complete
    report.residual = 0
    assert not check_cleanup(report, ["prefix:a"]).complete
    assert check_cleanup(report, ["prefix:a"], previously_cleaned_ids=("prefix:a",)).complete


def test_capability_alias_versions_and_invalid_declarations() -> None:
    old = manifest()
    old["probe_version_manifest"] = old.pop("probe_version")
    assert parse_capability(old).claims_probe("retrieve")
    parsed = parse_capability_envelope({"ok": True, "probe_version": "1.3.0", "data": old})
    assert parsed.probe_version == "1.3"
    for updates in (
        {"probes": ["unknown"]},
        {"modes": ["invalid"]},
        {"params": {"retrieve_filters": "true"}},
        {"probe_version_manifest": "1.2"},
        {"audit_scopes_detail": {"extraction": True}},
    ):
        with pytest.raises(ProbeError):
            parse_capability(manifest(**updates))


def test_measurability_distinguishes_missing_information_and_unsupported() -> None:
    cap = parse_capability(
        manifest(
            params={"acl": "none", "retrieve_filters": True},
            audit_scopes_detail={"corpus_stats": ["document_meta"]},
        )
    )
    requirements = [
        MetricRequirement("recall", frozenset({"retrieve"})),
        MetricRequirement("acl", frozenset({"retrieve"}), requires_acl=True),
        MetricRequirement(
            "stale", frozenset({"audit"}), required_audit_blocks=("corpus_stats.document_meta",)
        ),
        MetricRequirement(
            "extract", frozenset({"audit"}), required_audit_blocks=("extraction.entities",)
        ),
    ]
    result = assess_metrics(cap, requirements, mode="whitebox")
    assert [r.status for r in result] == ["supported", "unsupported", "supported", "unknown"]
    assert parse_capability(manifest(probes=["inject"])).claims_probe("rollback")
    with pytest.raises(ProbeError):
        assess_metrics(cap, requirements, mode="greybox")


def test_legacy_constructors_keep_argument_order() -> None:
    target = ExtractionTarget("digest", {"old": "meta"})
    assert target.corpus_id is None and target.source_meta == {"old": "meta"}
    assert asdict(target)["text_digest"] == "digest"


def test_unrepresentable_numeric_score_is_contract_error() -> None:
    with pytest.raises(ProbeError) as err:
        parse_response(
            "retrieve", retrieval_payload(chunks=[{"doc_id": "A", "text": "x", "score": 10**1000}])
        )
    assert err.value.code == 2004
