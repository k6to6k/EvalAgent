"""N1 formal fresh-measurement service contract (without network/runner)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.evolve.fresh_measurement import (
    FreshMeasurementService, build_eval_handoff, build_separated_eligibility,
)
from openkb_eval.evolve.management.common import ApiError, RequestMeta
from openkb_eval.evolve.report_store_retest import build_fresh_measurement_provider

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT.parent / "openkb-eval_src" / "openkb-eval_20261224_fresh"
CONFIG = ROOT / "config" / "retest.json"


@pytest.fixture()
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FreshMeasurementService:
    if not (TOOL / "eval" / "report_store_company_119.db").is_file():
        pytest.skip("fresh company report_store not provisioned (external read-only data)")
    monkeypatch.setenv("OPENKB_EVAL_MAIN_ROOT", str(TOOL))
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "unit-token")
    provider = build_fresh_measurement_provider(CONFIG, measurements_dir=tmp_path / "measurements")
    return FreshMeasurementService(provider, None)


def _meta(key: str = "unit-key-1") -> RequestMeta:
    return RequestMeta(role="operator", user="Ops1", request_id="req_unit", idempotency_key=key)


def test_build_and_readiness_locks_metric_k_dataset_and_unverified_version(service: FreshMeasurementService) -> None:
    ready = service.readiness()
    assert ready["wired"] is True and ready["runner_ok"] is True
    assert ready["metric_ids"] == ["recall_in_domain"]
    assert ready["k"] == 5
    assert ready["target_id"] == "fastgpt_company_insurance" and ready["adapter_id"] == "fg_whitebox_company"
    assert ready["track"] == "PUBLIC"
    assert ready["dataset_id"] == "QA-D1" and ready["dataset_version"] == "7096430d542668be"
    assert ready["formal"] is True and ready["system_version_bound"] is False
    assert ready["system_version"] == "unverified:fastgpt-company-effective-version-unavailable"
    assert ready["task_id_prefix"] == "MEASURE"
    assert service.provider.require_system_version is False  # observation only


def test_request_is_deterministic_for_same_key_and_never_binds_real_version(service: FreshMeasurementService) -> None:
    rid1, req1 = service._request_for("unit-key-1", {})
    rid2, req2 = service._request_for("unit-key-1", {})
    rid3, req3 = service._request_for("unit-key-2", {})
    assert rid1 == rid2 == "measurement:unit-key-1" and rid3 == "measurement:unit-key-2"
    # Before the first durable submit, only stable identity/scope must match;
    # after submit the ledger is replayed byte-for-byte (tested in N2/N1 API).
    assert req1.binding == req2.binding
    assert req1.scope == req2.scope and req1.system_version == req2.system_version
    assert req1.binding.request_id != req3.binding.request_id
    assert req1.system_version == service.provider.baseline_system_version
    assert req1.source_task_id == "RUN-20261224-0001"
    assert req1.source_batch_id == "11dadfa2a1324bb387b3d7be9dad9dea"
    assert req1.scope.target_id == "fastgpt_company_insurance"
    assert req1.scope.datasets[0].dataset_version == "7096430d542668be"
    assert service.provider._task_id(rid1) == "MEASURE-" + __import__("hashlib").sha256(rid1.encode()).hexdigest()[:20]


def test_locked_scope_payload_validation(service: FreshMeasurementService) -> None:
    assert service._validate_payload({}) == {}
    assert service._validate_payload({"metric_ids": ["recall_in_domain"]})["metric_ids"] == ["recall_in_domain"]
    for bad in (
        {"metric_ids": ["recall_cross_domain"]},
        {"metric_ids": ["recall_in_domain", "ndcg"]},
        {"k": 10}, {"target_id": "other"}, {"dataset_id": "QA-D2"},
        {"unknown": True},
    ):
        with pytest.raises(ApiError) as exc:
            service._validate_payload(bad)
        assert exc.value.code == 1002
    with pytest.raises(ApiError):
        service._request_key({"request_key": "bad key!"}, _meta())
    assert service._request_key({}, _meta("idem-key")) == "idem-key"
    assert service._request_key({"request_key": "measurement:abc"}, _meta()) == "abc"


def test_viewer_cannot_start_measurement_and_unwired_service_fails_closed(service: FreshMeasurementService) -> None:
    viewer = RequestMeta(role="viewer", user="View1")
    with pytest.raises(ApiError) as exc:
        service.start({}, viewer)
    assert exc.value.code == 1004
    # No management wiring: lookup still reports not found, start refuses missing service in route layer.
    with pytest.raises(ApiError) as exc2:
        service.lookup("does-not-exist")
    assert exc2.value.code == 2001


def test_eval_handoff_exposes_required_fields_and_flag_missing_artifact(tmp_path: Path) -> None:
    out_dir = tmp_path / "req"
    runs = out_dir / "runs"
    runs.mkdir(parents=True)
    (runs / "RUN-X.json").write_text(json.dumps({
        "run_id": "RUN-X", "formal": True, "trigger_level": "T2",
        "versions": {"embed_model": "bge-base-zh-v1.5", "dim": 768, "probe_version": "1.0.0"},
        "dataset": {"sha256": "a" * 64, "n": 751},
        "corpus": {"n_docs": 1618, "n_chunks": 7203, "versionHash": "ec7d57363c7795cb",
                   "indexed_at": "2026-12-23T20:26:00", "overlay_docs": 5, "n_collections": 14},
        "kb": {"name": "fg_whitebox"},
    }), encoding="utf-8")
    (runs / "RUN-X.cases.jsonl").write_text('{"qid":"q1"}\n{"qid":"q2"}\n', encoding="utf-8")
    kwargs = dict(
        out_dir=out_dir, run_id="RUN-X", task_id="MEASURE-X", batch_id="batch-X",
        metric_ids=["recall_in_domain"], metric_versions={"recall_in_domain": "m-v1"},
        target_id="fastgpt", adapter_id="fg_whitebox", track="PUBLIC", dataset_id="QA-D1",
        dataset_version="ed723a175597a21a", qa_sha256="a" * 64, merged_qa_rows=751, k=5,
        system_version_sentinel="unverified:fastgpt-effective-version-unavailable",
        source_task_id="RUN-20261220-0002", source_batch_id="e5bc16dffc724ff7930a2324bbb1a8c6",
    )
    handoff = build_eval_handoff(**kwargs)
    assert handoff["schema"] == "openkb.eval-new-measurement-handoff.v1"
    assert handoff["required_fields_complete"] is True and handoff["missing"] == []
    required = handoff["required_fields"]
    assert required["formal"] is True and required["trigger_level"] == "T2"
    assert required["metric_ids"] == ["recall_in_domain"]
    assert required["per_case_results"]["rows"] == 2
    assert len(required["per_case_results"]["sha256"]) == 64
    assert required["per_case_results"]["content_included"] is False
    assert required["version_fingerprints"]["probe_version"] == "1.0.0"
    assert required["version_fingerprints"]["corpus"] == {
        "kb": "fg_whitebox", "n_docs": 1618, "n_chunks": 7203,
        "version_hash": "ec7d57363c7795cb", "indexed_at": "2026-12-23T20:26:00",
        "overlay_docs": 5, "n_collections": 14,
    }
    assert handoff["versions"]["corpus_version_hash"] == "ec7d57363c7795cb"
    assert handoff["versions"]["retrieval_service_effective_version"]["status"] == "unavailable"
    assert handoff["versions"]["retrieval_service_effective_version"]["value"] is None
    assert handoff["versions"]["executor_receipt"]["status"] == "not_applicable"
    assert handoff["versions"]["same_window_baseline"]["available"] is False
    assert required["version_fingerprints"]["metric_versions"] == {"recall_in_domain": "m-v1"}
    assert required["version_fingerprints"]["system_version"]["bound"] is False
    assert handoff["baseline"]["measurement_only"] is True and handoff["baseline"]["gain_confirmation_eligible"] is False
    assert "同窗口" in handoff["baseline"]["same_window_baseline_advice"]

    # Missing real RUN evidence must not be silently filled with placeholders.
    (runs / "RUN-X.cases.jsonl").unlink()
    (runs / "RUN-X.json").unlink()
    missing = build_eval_handoff(**kwargs)
    assert missing["required_fields_complete"] is False
    assert {"formal", "trigger_level(T2)", "per_case_results", "version_fingerprints.versions", "corpus.versionHash"} <= set(missing["missing"])


def test_eligibility_separates_readonly_measurement_change_and_gain() -> None:
    eligible = build_separated_eligibility(True)
    assert eligible["read_only_measurement"]["eligible"] is True and eligible["read_only_measurement"]["reasons"] == []
    assert eligible["authorized_change"]["eligible"] is False
    assert eligible["formal_gain"]["eligible"] is False
    assert "无受控检索配置写/撤销协议" in eligible["authorized_change"]["reasons"][0]
    assert "无两周期观察" in eligible["formal_gain"]["reasons"]
    blocked = build_separated_eligibility(False)
    assert blocked["read_only_measurement"]["eligible"] is False and blocked["read_only_measurement"]["reasons"]
