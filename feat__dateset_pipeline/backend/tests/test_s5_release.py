import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openkb_s4.api.s5 import RunInput
from openkb_s4.config import Settings
from openkb_s4.main import create_app
from openkb_s4.security import ApiError
from openkb_s4.services import s5

HANDOFF = "b162208f-2cdc-4330-b6dc-1ff94bb2ec1b"


def case(tmp_path: Path):
    row = SimpleNamespace(id=HANDOFF, import_id="import", status="S5_ACK", snapshot_hash="a" * 64,
                          manifest_ref={"sha256": "b" * 64})
    manifest = {"business_batch_id": "B-2026-12-14-QAD1", "files": {"units_for_s5.jsonl": {"sha256": "c" * 64}}}
    handoff = s5.Handoff(row, SimpleNamespace(), tmp_path, manifest)
    unit = {
        "unit_id": "QAD1-0001", "dataset": "QA-D1", "question": "What applies?",
        "source": "synthetic", "difficulty": "easy", "content_revision": "d" * 64,
        "metadata": {"lang": "en", "domain": "finance", "generation_model": "model",
                     "created_at": "2026-12-14T00:00:00Z"},
        "gold": {"answer_points": ["A rule applies."], "gold_doc_ids": ["doc"],
                 "gold_spans": [], "expected_refusal": False},
    }
    assignment = {
        "snapshot_hash": "a" * 64, "manifest_sha256": "b" * 64, "version": "1.0.0",
        "units": [{"source_unit_id": unit["unit_id"], "content_revision": unit["content_revision"],
                   "unit_id": "QA-D1-0001", "link": "urn:source:doc", "seed_id": "seed-1",
                   "chain": [{"stage": "S1"}, {"stage": "S4"}]}],
    }
    return handoff, unit, assignment


def test_compiles_visible_routes_and_disabled_config():
    paths = create_app(Settings()).openapi()["paths"]
    assert "/api/s4/v2/s5/handoffs/{handoff_id}/jobs" in paths
    assert "/api/s4/v2/handoffs/{handoff_id}/receipts" in paths
    assert RunInput.model_validate({
        "operation": "prepare", "request_id": HANDOFF, "snapshot_hash": "a" * 64,
    }).request_id == HANDOFF
    with pytest.raises(ApiError, match="尚未配置"):
        s5.Runtime.load(Settings())


@pytest.mark.asyncio
async def test_other_roles_cannot_access_s5_handoff(tmp_path):
    handoff, _, _ = case(tmp_path)
    with pytest.raises(ApiError) as rejected:
        await s5.authorize_handoff(None, SimpleNamespace(roles=["lead"]), handoff.row)
    assert rejected.value.status == 403


def test_plan_uses_frozen_content_and_refuses_missing_or_stale_assignment(tmp_path):
    handoff, unit, assignment = case(tmp_path)
    plan = s5.make_plan(handoff, assignment, [unit])
    assert plan["units"][0]["case"] == unit["question"]
    assert plan["units"][0]["source_file_sha256"] == "c" * 64
    assert plan["units"][0]["native_mapping"]["unit_revision"] == "d" * 64
    with pytest.raises(ApiError, match="清单摘要"):
        s5.make_plan(handoff, {**assignment, "manifest_sha256": "e" * 64}, [unit])
    with pytest.raises(ApiError, match="seed_id"):
        s5.make_plan(handoff, {**assignment, "units": [{**assignment["units"][0], "seed_id": ""}]}, [unit])


def test_file_inventory_rejects_lost_deliverable(tmp_path):
    for name in s5.DELIVERABLES:
        (tmp_path / name).write_text(name, encoding="utf-8")
    assert len(s5.file_inventory(tmp_path, tmp_path)) == 6
    (tmp_path / "gold.jsonl").unlink()
    with pytest.raises(ApiError, match="完整六文件"):
        s5.file_inventory(tmp_path, tmp_path)


def test_checks_flat_s5_signed_evidence_against_s4_scope(tmp_path):
    handoff, unit, assignment = case(tmp_path)
    handoff.store.read_json = lambda _: {"s3_report": {"checked": 2, "passed": 1}}
    plan = s5.make_plan(handoff, assignment, [unit])
    runtime = SimpleNamespace(evidence_dir=tmp_path / "evidence")
    evidence = runtime.evidence_dir / plan["batch_id"]
    evidence.mkdir(parents=True)
    (tmp_path / "observation_units.jsonl").write_text(json.dumps({"unit_id": "QAD1-0001"}), encoding="utf-8")
    (tmp_path / "s4_report.json").write_text(json.dumps({"full_dual": True, "batch_identity": {"source_ref": {}}}), encoding="utf-8")
    (evidence / "s4.json").write_text(json.dumps({"sampled_unit_ids": ["QA-D1-0001"]}), encoding="utf-8")
    (evidence / "s3.json").write_text(json.dumps({"candidates": 2, "candidate_results": ["pass", "fail"]}), encoding="utf-8")
    s5.verify_input_evidence(runtime, plan, handoff)
    (evidence / "s3.json").write_text(json.dumps({"candidates": 1, "candidate_results": ["pass"]}), encoding="utf-8")
    with pytest.raises(ApiError, match="候选分母"):
        s5.verify_input_evidence(runtime, plan, handoff)


@pytest.mark.asyncio
async def test_stage_sequence_preserves_official_ledger_fact(tmp_path, monkeypatch):
    handoff, unit, assignment = case(tmp_path)
    (tmp_path / "units_for_s5.jsonl").write_text(json.dumps(unit), encoding="utf-8")
    (tmp_path / f"{HANDOFF}.json").write_text(json.dumps(assignment), encoding="utf-8")
    runtime = s5.Runtime(tmp_path, tmp_path, tmp_path, tmp_path, "receiver:s5", {"person": tmp_path},
                         tmp_path, tmp_path, tmp_path / "evidence", tmp_path / "ledger.sqlite")
    monkeypatch.setattr(s5.Runtime, "load", lambda _: runtime)
    monkeypatch.setattr(s5, "lock_scope", AsyncMock())
    monkeypatch.setattr(s5, "load_handoff", AsyncMock(return_value=handoff))
    actor = SimpleNamespace(id="actor", active=True, person_id="person")
    db = SimpleNamespace(get=AsyncMock(return_value=actor))
    jobs = {}

    async def prior(_db, _id, job_id):
        return jobs[job_id]

    monkeypatch.setattr(s5, "get_job", prior)
    calls = []

    async def invoke(_self, action, plan, *args):
        calls.append(action)
        if action in {"prepare", "submit"}:
            folder = (tmp_path / plan).parent / ("six-files" if action == "prepare" else "published")
            folder.mkdir(exist_ok=True)
            for name in s5.DELIVERABLES:
                (folder / name).write_text(name, encoding="utf-8")
        if action == "check":
            return {"release_authorized": True, "receipt": {"receipt_id": "receipt"}}
        if action == "sign":
            return {"receipt_state": "signed"}
        if action == "submit":
            return {"ledger": {"mode": "official", "state": "released"}, "published": str(folder)}
        return {}

    monkeypatch.setattr(s5.Runtime, "command", invoke)
    for action, previous in s5.OPERATIONS.items():
        job = SimpleNamespace(creator_id="actor", state="DONE", payload={
            "operation": action, "previous_job_id": previous, "handoff_id": HANDOFF,
            "snapshot_hash": handoff.row.snapshot_hash,
        })
        job.result = await s5.run_release_job(db, Settings(), job)
        jobs[action] = job
    assert calls == ["prepare", "snapshot", "snapshot", "check", "snapshot", "sign", "snapshot", "submit"]
    assert jobs["submit"].result["ledger"]["state"] == "released"
    assert set(jobs["submit"].result["files"]) == s5.DELIVERABLES
