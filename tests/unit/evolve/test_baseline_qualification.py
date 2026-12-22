"""P0-4 baseline discovery/qualification: positive and negative fixtures.

These fixtures exercise the qualification logic only; the real acceptance
evidence is produced by a live local probe/metric run and is kept in the
handoff directory.  No network or external service is used here.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from openkb_eval.evolve.baseline_qualification import (
    BaselineExpectation,
    discover_report_store_candidates,
    qualify_report_store_baseline,
)

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
TARGET_VERSION = "sha256:66fd36f8cb6523ee4e44f49127eb4710e36a3d7b3f460934dc0d1520ba424304"
DATASET_FP = "39660ede35369302ecc037cc7780747f575a714de9ec55cc0c5f7e803823e40a"
CORPUS_FP = "f0c19669712585f7a5798d7a264d8e961e7189e8dd88a78bf7bd3317911cd376"


def _store(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "report_store.db"
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT, payload TEXT);"
            "CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT);"
        )
    return path


def _payload(*, status: str = "completed", dataset: str = "QA-D3",
             record_kind: str = "formal", reportable: bool = True,
             origin: str | None = None, sample: int = 220,
             version: str = "39660ede35369302", presentation: bool = True) -> dict:
    result = {
        "metric_id": "recall_multi_hop",
        "tested_system": "wiki_zh", "adapter_id": "httpjson", "track": "PUBLIC",
        "value": 0.0, "unit": "ratio", "status": "red",
        "record_kind": record_kind, "diagnostic_id": None,
        "qualification": {"reportable": reportable, "reason": None if reportable else "not enough"},
        "provenance": {
            "dataset_versions": {dataset: version},
            "registry_version": "registry-v1", "scoring_version": "result-policy-v2",
            "trigger_level": "T2", "material_origin": origin,
            "execution_profile": "deterministic",
        },
        "datasets": [{"dataset_id": dataset, "version": version,
                      "sampling_strategy": "all", "selected_count": sample}],
        "sample": {"valid_count": sample, "total_count": sample, "excluded_count": 0},
        "coverage": {"complete": True},
        "presentation": {"eligible_by_sample_size": presentation},
    }
    return {
        "batch_id": "batch-1", "scope": {"tested_system": "wiki_zh", "adapter_id": "httpjson", "track": "PUBLIC"},
        "status": status, "started_at": "2026-12-21T08:00:00+00:00",
        "finished_at": "2026-12-21T08:01:00+00:00", "diagnostic_id": None,
        "results": [result],
    }


def _insert(store: Path, run_id: str, batch_id: str, payload: dict) -> None:
    with sqlite3.connect(store) as db:
        db.execute("INSERT INTO eval_batches VALUES (?,?,?)", (batch_id, "wiki_zh", json.dumps(payload)))
        db.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (batch_id, run_id))


def _expectation(**overrides) -> BaselineExpectation:
    base = dict(
        task_id="RUN-20261221-0001", batch_id="batch-1", target_id="wiki_zh",
        adapter_id="httpjson", track="PUBLIC", dataset_id="QA-D3",
        dataset_version="39660ede35369302", sampling_ref="all",
        metric_ids=("recall_multi_hop",), level="T2",
        system_version=TARGET_VERSION,
        system_version_before=TARGET_VERSION, system_version_after=TARGET_VERSION,
        corpus_fingerprint=CORPUS_FP, dataset_fingerprint=DATASET_FP,
    )
    base.update(overrides)
    return BaselineExpectation(**base)


def test_qualified_batch_with_before_after_version_binding_is_accepted(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _insert(store, "RUN-20261221-0001", "batch-1", _payload())
    report = qualify_report_store_baseline(store, _expectation(), now=NOW)
    assert report["qualified"] is True, report["reasons"]
    assert report["selected"]["batch_id"] == "batch-1"
    assert report["selected"]["run_id"] == "RUN-20261221-0001"
    assert report["reportability"]["status"] == "reportable"
    assert report["lamp_eligibility"]["status"] == "eligible"
    assert report["selected"]["system_version"]["source"] == "before_after_target_manifest"
    assert report["selected"]["source"]["corpus_binding"] == "baseline_manifest"
    assert report["threshold_or_metric_changed"] is False
    assert report["unresolved_contracts"]


def test_shipped_009_style_diagnostic_batch_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    payload = _payload(record_kind="diagnostic", reportable=False, sample=21, version="wiki-v1",
                       dataset="QA-D3", presentation=False)
    payload["results"][0]["metric_id"] = "recall_multi_hop"
    _insert(store, "RUN-20261221-0001", "batch-1", payload)
    report = qualify_report_store_baseline(store, _expectation(dataset_version="wiki-v1"), now=NOW)
    assert report["qualified"] is False
    assert any("RECORD_KIND_NOT_FORMAL" in r for r in report["reasons"])
    assert any("NOT_REPORTABLE" in r for r in report["reasons"])


def test_missing_version_binding_is_rejected_not_relabelled(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _insert(store, "RUN-20261221-0001", "batch-1", _payload())
    report = qualify_report_store_baseline(store, _expectation(
        system_version_before=None, system_version_after=None,
    ), now=NOW)
    assert report["qualified"] is False
    assert "SYSTEM_VERSION_UNVERIFIED" in report["reasons"]


def test_missing_corpus_manifest_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _insert(store, "RUN-20261221-0001", "batch-1", _payload())
    report = qualify_report_store_baseline(store, _expectation(corpus_fingerprint=""), now=NOW)
    assert report["qualified"] is False
    assert "CORPUS_COMPARABILITY_UNVERIFIED" in report["reasons"]


def test_synthetic_or_wrong_metric_version_or_wrong_target_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    payload = _payload(origin="synthetic-fixture")
    _insert(store, "RUN-20261221-0001", "batch-1", payload)
    report = qualify_report_store_baseline(store, _expectation(), now=NOW)
    assert report["qualified"] is False
    assert any("MATERIAL_ORIGIN_SYNTHETIC" in r for r in report["reasons"])

    store2 = _store(tmp_path / "two")
    _insert(store2, "RUN-20261221-0001", "batch-1", _payload())
    report2 = qualify_report_store_baseline(store2, _expectation(
        metric_versions={"recall_multi_hop": "wrong:version"},
    ), now=NOW)
    assert report2["qualified"] is False
    assert any("METRIC_VERSION_MISMATCH" in r for r in report2["reasons"])

    report3 = qualify_report_store_baseline(store2, _expectation(adapter_id="other-adapter"), now=NOW)
    assert report3["qualified"] is False
    assert "BASELINE_SCOPE_MISMATCH" in report3["reasons"]


def test_explicit_selection_does_not_choose_latest(tmp_path: Path) -> None:
    store = _store(tmp_path)
    old = _payload()
    old["batch_id"] = "batch-old"
    old["finished_at"] = "2026-12-20T08:01:00+00:00"
    old["started_at"] = "2026-12-20T08:00:00+00:00"
    newer = _payload()
    newer["batch_id"] = "batch-new"
    _insert(store, "RUN-20261220-0001", "batch-old", old)
    _insert(store, "RUN-20261221-0001", "batch-new", newer)
    report = qualify_report_store_baseline(store, _expectation(
        task_id="RUN-20261220-0001", batch_id="batch-old",
    ), now=NOW)
    assert report["qualified"] is True, report["reasons"]
    assert report["selected"]["batch_id"] == "batch-old"
    discovery = discover_report_store_candidates(store, _expectation(
        task_id="RUN-20261220-0001", batch_id="batch-old",
    ), now=NOW)
    assert len(discovery["candidates"]) == 2
    assert discovery["selected_batch"] == "batch-old"


def test_missing_explicit_selection_does_not_fall_back_to_other_batch(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _insert(store, "RUN-20261221-0001", "batch-1", _payload())
    report = qualify_report_store_baseline(store, _expectation(batch_id="no-such-batch"), now=NOW)
    assert report["qualified"] is False
    assert "BASELINE_SELECTION_NOT_FOUND" in report["reasons"]


def test_retest_batch_cannot_be_reused_as_baseline(tmp_path: Path) -> None:
    store = _store(tmp_path)
    payload = _payload()
    payload["results"][0]["retest"] = {"cycle_id": "rollback:x"}
    _insert(store, "RUN-20261221-0001", "batch-1", payload)
    report = qualify_report_store_baseline(store, _expectation(), now=NOW)
    assert report["qualified"] is False
    assert any("BASELINE_IS_RETEST" in r for r in report["reasons"])
