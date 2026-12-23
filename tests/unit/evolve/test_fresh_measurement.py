"""N1 formal fresh-measurement service contract (without network/runner)."""
from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.evolve.fresh_measurement import FreshMeasurementService
from openkb_eval.evolve.management.common import ApiError, RequestMeta
from openkb_eval.evolve.report_store_retest import build_fresh_measurement_provider

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT.parent / "openkb-eval_src" / "openkb-eval-main" / "openkb-eval-main"
CONFIG = ROOT / "config" / "retest.json"


@pytest.fixture()
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FreshMeasurementService:
    if not (TOOL / "eval" / "report_store.db").is_file():
        pytest.skip("real tool report_store not provisioned (external read-only data)")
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
    assert ready["target_id"] == "fastgpt" and ready["adapter_id"] == "fg_whitebox"
    assert ready["track"] == "PUBLIC"
    assert ready["dataset_id"] == "QA-D1" and ready["dataset_version"] == "ed723a175597a21a"
    assert ready["formal"] is True and ready["system_version_bound"] is False
    assert ready["system_version"] == "unverified:fastgpt-effective-version-unavailable"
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
    assert req1.source_task_id == "RUN-20261220-0002"
    assert req1.source_batch_id == "e5bc16dffc724ff7930a2324bbb1a8c6"
    assert req1.scope.target_id == "fastgpt"
    assert req1.scope.datasets[0].dataset_version == "ed723a175597a21a"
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
