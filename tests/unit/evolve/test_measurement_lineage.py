"""T1 / P0-10: truthful real-batch -> Perception lineage and target identity."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from openkb_eval.evolve.measurement_lineage import (
    classify_corpus_snapshot, probe_measurements, resolve_target_identity,
)
from openkb_eval.evolve.target_version_provenance import audit_retest_config

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT.parent / "openkb-eval_src" / "openkb-eval-main" / "openkb-eval-main"
REPORT_STORE = TOOL / "eval" / "report_store.db"
SHARED = TOOL / "eval" / "agent_input" / "shared_v13.sqlite3"
RULES = ROOT / "data" / "fastgpt_e2e" / "fastgpt_recall_rules.yaml"
RETEST = ROOT / "config" / "retest.json"
E5BC = "e5bc16dffc724ff7930a2324bbb1a8c6"
UNKNOWN_BATCHES = (
    "3e6d1a6e5fd149f5ad9cedcb430bba46",
    "59961b1b6a73447980c81b092b4156e4",
    "5c0ed790f4ae45e5a243324551e66772",
)


def test_snapshot_classifier_marks_current_historical_and_unregistered() -> None:
    current = classify_corpus_snapshot({
        "corpus": "c6390efdbf7851de", "n_docs": 1613, "n_chunks": 7198, "unique_doc_keys": 1597,
    })
    assert current["relation"] == "current_formal_expected_snapshot"
    assert current["matches_expected_formal_snapshot"] is True
    assert current["period_stage"] == 4
    stage1 = classify_corpus_snapshot({
        "corpus": "22a2ed1f4b586d0b", "n_docs": 500, "n_chunks": 2355, "unique_doc_keys": 496,
    })
    assert stage1["relation"] == "historical_controlled_growth_period"
    assert stage1["period_stage"] == 1 and stage1["delta_vs_expected"]["n_docs"] == -1113
    newer = classify_corpus_snapshot({
        "corpus": "ec7d57363c7795cb", "n_docs": 1618, "n_chunks": 7203, "unique_doc_keys": 1602,
        "overlay_docs": 5,
    })
    assert newer["relation"] == "unregistered_snapshot"
    assert newer["matches_expected_formal_snapshot"] is False
    assert newer["delta_vs_expected"]["n_docs"] == 5
    assert newer["observed"]["overlay_docs"] == 5
    missing = classify_corpus_snapshot(None)
    assert missing["relation"] == "not_recorded" and missing["recorded"] is False


def test_unknown_target_in_either_store_is_not_attributed_to_fastgpt() -> None:
    ok = resolve_target_identity("fastgpt", "fastgpt", "fastgpt", target_id="fastgpt", adapter_id="fg_whitebox")
    assert ok["verified_for_target"] is True
    bad = resolve_target_identity("unknown", "unknown", "fastgpt", target_id="fastgpt", adapter_id="fg_whitebox")
    assert bad["verified_for_target"] is False
    assert "unknown" in bad["reason"] and "FastGPT" in bad["reason"]
    mismatch = resolve_target_identity("fastgpt", "anythingllm", "fastgpt", target_id="fastgpt")
    assert mismatch["verified_for_target"] is False


def test_retest_config_never_presents_corpus_hash_as_company_version(monkeypatch: pytest.MonkeyPatch) -> None:
    # 2026-12-25 fresh-baseline switch: production retest.json now targets the
    # company insurance library / QA-D1-company-119 observation baseline.
    fresh_tool = ROOT.parent / "openkb-eval_src" / "openkb-eval_20261224_fresh"
    monkeypatch.setenv("OPENKB_EVAL_MAIN_ROOT", str(fresh_tool))
    audit = audit_retest_config(RETEST, base_dir=ROOT, target_id="fastgpt_company_insurance")
    data = audit.to_dict() if hasattr(audit, "to_dict") else audit
    assert data["target_id"] == "fastgpt_company_insurance"
    assert data["current_version_kind"] == "unavailable"
    assert data["target_version"]["status"] == "unavailable"
    assert data["baseline_is_wiki_state_digest"] is False
    assert data["target_version"]["controlled_retrieval_supported"] is False
    assert data["comparison"]["allowed"] is False
    assert data["baseline_system_version"] == "unverified:fastgpt-company-effective-version-unavailable"
    assert "66fd36f8" not in str(data["baseline_system_version"])
    assert "results/wiki_retrieval_config.json" not in str(data["baseline_system_version"])
    assert "e4e06c870a061b1c" not in str(data["baseline_system_version"])


@pytest.mark.skipif(not (REPORT_STORE.is_file() and SHARED.is_file() and RULES.is_file()),
                    reason="real tool report_store/shared_v13 data not provisioned (external read-only data)")
def test_real_report_batches_to_perception_with_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVAL_MAIN_ROOT", str(TOOL))
    before_report = hashlib.sha256(REPORT_STORE.read_bytes()).hexdigest()
    before_shared = hashlib.sha256(SHARED.read_bytes()).hexdigest()
    result = probe_measurements(
        report_store=REPORT_STORE, shared_db=SHARED, rules_path=RULES,
        retest_config=RETEST, base_dir=ROOT,
        batch_ids=[E5BC, *UNKNOWN_BATCHES], include_phases=True,
    )
    assert hashlib.sha256(REPORT_STORE.read_bytes()).hexdigest() == before_report
    assert hashlib.sha256(SHARED.read_bytes()).hexdigest() == before_shared
    assert result["schema"] == "openkb-eval->perception-real-data-probe-v1"
    assert result["summary"]["batch_count"] == 4
    assert result["summary"]["incident_persisted_count"] == 0
    assert result["summary"]["formal_incident_eligible_batches"] == []
    assert result["summary"]["preview_rule_matched_batches"] == [E5BC, *UNKNOWN_BATCHES]
    by_id = {b["batch_id"]: b for b in result["batches"]}
    e5 = by_id[E5BC]
    assert e5["identification"]["target"]["verified_for_target"] is True
    assert e5["metric"]["report"]["value"] == pytest.approx(0.3090909090909091)
    assert e5["metric"]["report"]["sample"]["valid_count"] == 220
    assert e5["perception"]["verdict"]["finding"] == "rule_threshold_matched_but_formal_gate_blocked"
    assert e5["perception"]["verdict"]["preview_matches_rules"] is True
    assert e5["perception"]["verdict"]["formal_incident_eligible"] is False
    assert e5["perception"]["verdict"]["incident_persisted"] is False
    assert e5["identification"]["corpus"]["relation"] == "unregistered_snapshot"
    assert e5["identification"]["corpus"]["delta_vs_expected"]["n_docs"] == 5
    failed_checks = [c["name"] for c in e5["checks"] if not c["ok"]]
    assert "corpus_snapshot_matches_expected_formal" in failed_checks
    for batch_id in UNKNOWN_BATCHES:
        item = by_id[batch_id]
        assert item["identification"]["target"]["verified_for_target"] is False
        assert item["metric"]["report"]["value"] == pytest.approx(0.3227272727272727)
        assert item["perception"]["verdict"]["formal_incident_eligible"] is False
        assert item["perception"]["verdict"]["incident_persisted"] is False
        assert item["perception"]["verdict"]["preview_matches_rules"] is True
        assert "tested_system_verified_for_target" in [c["name"] for c in item["checks"] if not c["ok"]]
    assert result["version_provenance"]["target_version"]["status"] == "unavailable"
    assert result["version_provenance"]["comparison"]["allowed"] is False
    assert result["inputs"]["rules_path"].replace("\\", "/").endswith("data/fastgpt_e2e/fastgpt_recall_rules.yaml")
