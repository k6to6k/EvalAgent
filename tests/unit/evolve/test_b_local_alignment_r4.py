"""R4: formal retest must bind returned provenance.system_version."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from openkb_eval.agent_core.models import DatasetRef
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider
from openkb_eval.evolve.verification_metric import (
    RetestBinding, VerificationCycle, VerificationRequest, VerificationScope,
)

TARGET = "s4_candidates"
ADAPTER = "httpjson"
QA = "QA-D1"
METRIC = "recall_in_domain"
BEFORE = "sha256:before"
BASE_RUN = "RUN-20261220-0001"
BASE_BATCH = "88c8c30811634344944808f049644989"


def _qa(tmp_path: Path) -> tuple[Path, str]:
    qa = tmp_path / "qa.jsonl"
    qa.write_text('{"case_id":"c1"}\n', encoding="utf-8")
    return qa, hashlib.sha256(qa.read_bytes()).hexdigest()[:16]


def _store(path: Path) -> None:
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT, payload TEXT);"
            "CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT);"
        )


def _provider(tmp_path: Path, *, formal: bool = True, **overrides) -> tuple[ReportStoreRetestProvider, VerificationRequest]:
    qa, version = _qa(tmp_path)
    baseline = tmp_path / "baseline.db"
    _store(baseline)
    (tmp_path / "adapter.yaml").write_text("name: fixture\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "metrics_run_adapter.py").write_text("# fixture\n", encoding="utf-8")
    options = dict(
        baseline_store=baseline, baseline_task_id=BASE_RUN,
        baseline_batch_id=BASE_BATCH, baseline_system_version=BEFORE,
        current_version=lambda: BEFORE, dependency_root=tmp_path,
        adapter_config=tmp_path / "adapter.yaml", base_url="http://127.0.0.1:18999",
        qa_path=qa, dataset_id=QA, dataset_version=version, target_id=TARGET,
        adapter_id=ADAPTER, track="PRIVATE", metric_ids=[METRIC],
        retests_dir=tmp_path / "retests", prefix=TARGET, formal=formal,
    )
    options.update(overrides)
    provider = ReportStoreRetestProvider(**options)
    now = utcnow()
    request = VerificationRequest(
        binding=RetestBinding(proposal_ref="proposal:R4", cycle_id="cycle:R4", request_id="retest:R4"),
        cycle=VerificationCycle(cycle_id="cycle:R4", starts_at=now - timedelta(seconds=1),
                                ends_at=now + timedelta(hours=1)),
        requested_at=now, scope=provider.scope, system_version=BEFORE,
        source_task_id=provider.baseline_task_id, source_batch_id=provider.baseline_batch_id,
        metric_versions={METRIC: "registry-v1:policy-v1"}, is_mock=False,
    )
    return provider, request


def _payload(request: VerificationRequest, provider: ReportStoreRetestProvider, *,
             with_version: bool) -> dict:
    provenance = {
        "registry_version": "registry-v1", "scoring_version": "policy-v1",
        "trigger_level": "T2", "material_origin": "registered_resources",
    }
    if with_version:
        provenance["system_version"] = BEFORE
    now = request.requested_at
    return {
        "batch_id": "new-batch-000000000000000000000001",
        "scope": {"task_id": "s4_candidates", "adapter_id": ADAPTER,
                  "tested_system": TARGET, "track": "PRIVATE"},
        "status": "completed",
        "started_at": (now + timedelta(milliseconds=10)).isoformat(),
        "finished_at": (now + timedelta(milliseconds=20)).isoformat(),
        "results": [{
            "metric_id": METRIC, "metric_run_id": f"{METRIC}:{QA}",
            "task_id": "s4_candidates", "adapter_id": ADAPTER,
            "tested_system": TARGET, "track": "PRIVATE", "value": 0.8492,
            "unit": "ratio", "status": "red", "reason": None,
            "diagnostic_id": None, "record_kind": "formal",
            "confidence_interval": {"lower": 0.8392, "upper": 0.8592},
            "sample": {"valid_count": 252, "total_count": 252},
            "coverage": {"complete": True, "selected_count": 252},
            "qualification": {"reportable": True, "reason": None},
            "datasets": [{"dataset_id": QA,
                          "version": request.scope.datasets[0].dataset_version,
                          "sampling_strategy": "all", "selected_count": 252}],
            "provenance": provenance,
        }],
    }


def _run_batch(provider: ReportStoreRetestProvider, request: VerificationRequest, payload: dict):
    return provider._batch(
        "RUN-20261221-9999", "new-batch-000000000000000000000001", payload,
        task_id="s4_candidates", system_version=BEFORE, request=request,
        store_path=provider.retests_dir / "out.db",
    )


def test_formal_retest_rejects_missing_system_version(tmp_path: Path) -> None:
    provider, request = _provider(tmp_path, formal=True)
    with pytest.raises(ProposalLifecycleError, match="缺少 system_version"):
        _run_batch(provider, request, _payload(request, provider, with_version=False))


def test_formal_retest_accepts_matching_system_version(tmp_path: Path) -> None:
    provider, request = _provider(tmp_path, formal=True)
    batch = _run_batch(provider, request, _payload(request, provider, with_version=True))
    assert batch is not None
    assert batch.metrics[0].sample_size == 252
    assert batch.metrics[0].value == pytest.approx(0.8492)


def test_nonformal_retest_may_omit_system_version(tmp_path: Path) -> None:
    provider, request = _provider(tmp_path, formal=False)
    batch = _run_batch(provider, request, _payload(request, provider, with_version=False))
    assert batch is not None


def test_formal_retest_rejects_target_identity_mismatch(tmp_path: Path) -> None:
    provider, request = _provider(tmp_path, formal=True)
    payload = _payload(request, provider, with_version=True)
    payload["results"][0]["tested_system"] = "unknown"
    with pytest.raises(ProposalLifecycleError, match="目标"):
        _run_batch(provider, request, payload)


def test_retest_config_formal_defaults_require_system_version(tmp_path: Path) -> None:
    provider, _ = _provider(tmp_path, formal=True)
    assert provider.require_system_version is True
    other = tmp_path / "nonformal"
    other.mkdir()
    provider2, _ = _provider(other, formal=False)
    assert provider2.require_system_version is False
