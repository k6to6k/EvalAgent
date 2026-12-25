"""W1 regressions: independent calibration consumer and fail-closed capability report.

Migrated from B to the A package layout: ``openkb_eval.core`` imports became
``openkb_eval.agent_core``.  The consumer is now ``judge_consumer.py`` at the
A repo root and uses :mod:`openkb_eval.judge.provider_client`.
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from judge_consumer import create_consumer_app
from openkb_eval.agent_core.agent_settings import Approver
from openkb_eval.evolve.formal_assembly import inspect_formal_capabilities


def _state(version: str) -> dict:
    return {"judge_version": version, "prompt_version": "p" + version[-1],
            "canary_band": {"lower": 0.8, "upper": 1.0}, "iaa_kappa": 0.65}


def test_judge_consumer_reads_new_and_restored_versions_without_restart(tmp_path: Path) -> None:
    calibration = tmp_path / "calibration.json"
    calibration.write_text(json.dumps(_state("v1")), encoding="utf-8")
    client = TestClient(create_consumer_app(calibration))
    first = client.get("/health").json()
    assert first["status"] == "ok" and first["judge_version"] == "v1"
    calibration.write_text(json.dumps(_state("v2")), encoding="utf-8")
    second = client.get("/health").json()
    assert second["judge_version"] == "v2" and second["sha256"] != first["sha256"]
    policy = client.post("/v1/judge/policy", json={"iaa_kappa": 0.65}).json()
    assert policy["judge_version"] == "v2" and policy["within_calibration"] is True
    calibration.write_text(json.dumps(_state("v1")), encoding="utf-8")
    assert client.get("/health").json()["judge_version"] == "v1"


def test_formal_capabilities_fail_closed_and_never_claim_ready(tmp_path: Path) -> None:
    db = tmp_path / "handoff.sqlite"
    db.write_bytes(b"")
    calibration = tmp_path / "calibration.json"
    calibration.write_text(json.dumps(_state("v1")), encoding="utf-8")
    report = inspect_formal_capabilities(
        config_path=tmp_path / "missing-agent.yaml", handoff_db=db,
        accounts={"qa": {"role": "quality"}, "ops": {"role": "ops"}},
        approvers=(Approver("qa", "quality"), Approver("ops", "ops")),
        calibration_path=calibration, judge_consumer_url=None,
    )
    assert report["ready"] is False
    assert "agent_config" in report["missing"]
    assert "judge_consumer" in report["missing"]
    assert "probe" in report["missing"] and "llm" in report["missing"]
    by_name = {item["capability"]: item for item in report["capabilities"]}
    assert by_name["server_identity"]["available"] is True
    assert by_name["judge_calibration_state"]["judge_version"] == "v1"
    assert "password" not in json.dumps(report).lower()
