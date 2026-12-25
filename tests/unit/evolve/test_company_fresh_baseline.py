"""New 2026-12-25 company-fresh observation baseline configuration.

The user directed the baseline switch to the new ``openkb-eval_20261224_fresh``
package.  These tests lock the production configs to the fresh report-store
company batch and prove the existing measurement-only acceptance override
matches it without unlocking gain confirmation or formal two-cycle claims.

No external package, database, network, or credential is required here: the
fresh-batch shape is reduced to the fields consumed by
``apply_baseline_acceptance``; the acceptance/config values themselves are the
real production files in this repository.
"""
from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.evolve.baseline_acceptance import apply_baseline_acceptance

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config"
BASELINE_TASK = "RUN-20261224-0001"
BASELINE_BATCH = "11dadfa2a1324bb387b3d7be9dad9dea"
QA_VERSION = "7096430d542668be"
VALUE = 0.34729879131139635


def _load(name: str) -> dict:
    return json.loads((CONFIG / name).read_text(encoding="utf-8-sig"))


def _company_selected_report() -> dict:
    """Minimal report-store qualification selection matching the fresh batch."""
    return {
        "qualified": False,
        "reasons": ["SYSTEM_VERSION_UNVERIFIED", "SYSTEM_VERSION_BOUND"],
        "reportability": {"status": "reportable", "basis": "upstream qualification.reportable"},
        "lamp_eligibility": {
            "status": "ineligible",
            "basis": "at least one selected metric presentation.eligible_by_sample_size=false",
        },
        "selected": {
            "run_id": BASELINE_TASK,
            "batch_id": BASELINE_BATCH,
            "status": "completed",
            "reportability": {"status": "reportable"},
            "lamp_eligibility": {
                "status": "ineligible",
                "basis": "at least one selected metric presentation.eligible_by_sample_size=false",
            },
            "metrics": [
                {
                    "metric_id": "recall_in_domain",
                    "reportable": True,
                    "record_kind": "formal",
                    "sample_size": 119,
                    "value": VALUE,
                    "status": "observation",
                    "datasets": [
                        {
                            "dataset_id": "QA-D1",
                            "version": QA_VERSION,
                            "sampling_strategy": "all",
                            "selected_count": 119,
                        }
                    ],
                }
            ],
        },
    }


def test_linked_config_uses_company_fresh_baseline_and_default_stays_closed() -> None:
    default = _load("retest.json")
    linked = _load("retest.linked_test.json")
    acceptance = _load("baseline_acceptance.json")
    base = acceptance["baseline"]

    for cfg in (default, linked):
        assert cfg["target_id"] == base["target_id"] == "fastgpt_company_insurance"
        assert cfg["adapter_id"] == base["adapter_id"] == "fg_whitebox_company"
        assert cfg["transport"] == "httpjson"
        assert cfg["base_url"] == "http://127.0.0.1:8093"
        assert cfg["dataset_id"] == base["dataset_id"] == "QA-D1"
        assert cfg["dataset_version"] == base["dataset_version"] == QA_VERSION
        assert cfg["baseline_store"].endswith("/eval/report_store_company_119.db")
        assert cfg["qa_path"].endswith("/eval/datasets/QA-D1-company-119/qa.jsonl")
        assert cfg["baseline_task_id"] == base["task_id"] == BASELINE_TASK
        assert cfg["baseline_batch_id"] == base["batch_id"] == BASELINE_BATCH
        assert cfg["metric_ids"] == ["recall_in_domain"]
        assert cfg["level"] == base["level"] == "T0"
        assert cfg["track"] == base["track"] == "PUBLIC"
        assert cfg["prefix"] == "fastgpt_company_insurance"
        # Old HNU/old QA-D1 220 path must be gone from the production configs.
        assert "fg_whitebox" not in (cfg["adapter_id"],)
        assert "ed723a" not in json.dumps(cfg)
        assert "e5bc16df" not in json.dumps(cfg)

    assert default["runner_metric_ids"] == []
    assert default["scoped_retest_mode"] == "whole_batch"
    assert default["scoped_retest_authorization"]["approved"] is False
    assert default["scoped_retest_authorization"]["approved_by"] is None

    assert linked["runner_metric_ids"] == ["recall_in_domain"]
    assert linked["scoped_retest_mode"] == "scoped_linked_test"
    assert linked["scoped_retest_authorization"]["approved"] is True
    assert linked["scoped_retest_authorization"]["linked_test_only"] is True
    assert "2026-12-25" in linked["scoped_retest_authorization"]["approved_by"]


def test_baseline_acceptance_is_new_company_observation_only() -> None:
    acceptance = _load("baseline_acceptance.json")
    base = acceptance["baseline"]

    assert acceptance["accepted_at"] == "2026-12-25"
    assert acceptance["eligible_for"] == ["pretest_measurement", "retest_observation"]
    assert acceptance["gain_confirmation_eligible"] is False
    assert base["task_id"] == BASELINE_TASK
    assert base["batch_id"] == BASELINE_BATCH
    assert base["dataset_sha256"] == "7096430d542668bebfaad3e50685d4c2e2c216d924095e2196957ae1c2ff6706"
    assert base["value"] == VALUE
    assert base["sample_size"] == 119
    assert base["k"] == 5
    assert base["corpus_version"] == "e4e06c870a061b1c"
    assert base["docs"] == 557 and base["chunks"] == 3536
    assert "observation" in acceptance["note"]
    assert "119<200" in acceptance["note"]
    assert "不确认收益" in acceptance["note"]
    assert "fresh" in acceptance["authority"]
    # Deprecated HNU/old QA-D1 220 IDs must not appear as baseline fields.
    assert "ed723a" not in json.dumps(base)
    assert "e5bc16df" not in json.dumps(base)


def test_measurement_acceptance_matches_company_batch_but_never_unlocks_gain() -> None:
    linked = _load("retest.linked_test.json")
    report = _company_selected_report()

    out = apply_baseline_acceptance(
        report,
        config_path=CONFIG / "retest.linked_test.json",
        cfg=linked,
    )

    assert out["acceptance"]["matched"] is True
    assert out["acceptance"]["mismatches"] == []
    assert out["acceptance"]["gain_confirmation_eligible"] is False
    assert out["qualified"] is True
    assert out["reasons"] == []
    assert out["measurement_only"] is True
    assert out["gain_confirmation_eligible"] is False
    assert out["acceptance_override"] is True
    assert out["reportability"]["status"] == "reportable"
    # 119 < 200: still no lamp/formal-pass inference.
    assert out["lamp_eligibility"]["status"] == "ineligible"
    assert "仅用于测量/复测观察" in out["system_version"]["note"]
