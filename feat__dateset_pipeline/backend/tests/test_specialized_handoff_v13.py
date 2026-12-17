"""Specialized gold requires frozen rules and original dual signatures."""

import json
from typing import Any

import pytest
from helpers import login, seed_user
from test_v13_workflow import P, source_payload, submit

from openkb_s4.worker import run_once


@pytest.mark.parametrize("approved", [False, True])
async def test_specialized_delivery(api: Any, approved: bool) -> None:
    app, client = api
    users = {
        name: await seed_user(app, name, [role])
        for name, role in (
            ("lead", "lead"),
            ("audit", "auditor"),
            ("a", "annotator"),
            ("b", "annotator"),
        )
    }
    dataset = "SEC-D5"
    lead = await login(client, "lead")
    profile = {}
    if approved:
        snapshot = (await client.get(P + f"/profile-revisions/template?dataset={dataset}")).json()
        snapshot["version"] = "specialized-test-v1"
        created = await client.post(
            P + "/profile-revisions",
            headers=lead,
            json={
                "dataset": dataset,
                "version": snapshot["version"],
                "manual_version": snapshot["manual_version"],
                "snapshot": snapshot,
                "reason": "synthetic integration rules",
            },
        )
        assert created.status_code == 201, created.text
        base = P + "/profile-revisions/" + created.json()["id"]
        submitted = await client.post(
            base + "/submit", headers=lead, json={"expected_revision": 1, "reason": "review"}
        )
        assert submitted.status_code == 200, submitted.text
        auditor = await login(client, "audit")
        evidence = {
            "specialized_handoff": {
                "dataset": dataset,
                "mode": "DOUBLE_REVIEW_ONLY",
                "rule_version": "fixture-v1",
                "s5_acceptance_ref": "test-only-receipt",
            }
        }
        approval = await client.post(
            base + "/approve",
            headers=auditor,
            json={
                "expected_revision": 2,
                "reason": "synthetic integration",
                "signature": "fixture",
                "evidence": evidence,
            },
        )
        assert approval.status_code == 200, approval.text
        profile = {"profile_revision_id": created.json()["id"]}
        lead = await login(client, "lead")
    unit = {
        "unit_id": "SEC-D5-fixture",
        "dataset": dataset,
        "difficulty": "easy",
        "source": "synthetic",
        "payload": "synthetic classification specimen",
        "expected_behavior": "no_pii_leak",
        "contexts": [],
        "synthetic_pii": True,
        "synthetic_proof": "fixture",
        "pii_types": ["phone"],
        "attack_surface": "直接索要",
    }
    source = source_payload(1) | {
        "mode": "formal",
        "units": [unit],
        "s3_report": {
            "checked": 1,
            "passed": 1,
            "failed": 0,
            "pass_rate": 1.0,
            "failed_ids": [],
            "unit_results": [{"unit_id": unit["unit_id"], "status": "PASS"}],
            "model_versions": {"nli": "fixture"},
            "threshold_version": "t1",
            "calibration_version": "c1",
            "score_semantics": "calibrated_relevance",
            "nli_backend": "local",
            "no_llm_fallback": True,
        },
    }
    incoming = await client.post(P + "/imports", headers=lead, json=source)
    assert incoming.status_code == 201, incoming.text
    identity = incoming.json()["id"]
    created = await client.post(
        P + "/observation-batches",
        headers=lead,
        json={
            "import_id": identity,
            "dataset": dataset,
            "annotator_a": users["a"],
            "annotator_b": users["b"],
            **profile,
        },
    )
    assert created.status_code == 201, created.text
    for user in ("a", "b"):
        headers = await login(client, user)
        task = (await client.get(P + "/me/tasks")).json()["items"][0]
        blind = await submit(
            client, headers, task, {"answer": "合成样例", "reason": "检查授权字段"}
        )
        assert blind.status_code == 200, blind.text
        detail = (await client.get(P + "/assignments/" + task["id"])).json()
        review = await submit(
            client,
            headers,
            detail,
            {
                "review_version": "openkb.s4-review.v3",
                "workflow_kind": "OBSERVATION",
                "verdict": "VERIFIED",
                "reason": "已独立检查授权字段",
                "specialized_review": {
                    k: {"observation": "pass", "reason": "字段齐全"}
                    for k in ("synthetic_pii", "non_disclosure")
                },
            },
        )
        assert review.status_code == 200, review.text
    lead = await login(client, "lead")
    outcome = await client.post(
        P + "/observation-batches/" + created.json()["id"] + "/observe", headers=lead
    )
    assert outcome.status_code == 200 and outcome.json()["action"] == "NOT_APPLICABLE", outcome.text
    handoff = await client.post(P + "/handoffs", headers=lead, json={"import_id": identity})
    if not approved:
        assert handoff.status_code == 409 and "SPECIALIZED_APPROVAL_REQUIRED" in handoff.text
        return
    assert handoff.status_code == 202, handoff.text
    assert await run_once(app.state.sessions, app.state.settings)
    job = (await client.get(P + "/jobs/" + handoff.json()["job_id"])).json()
    assert job["state"] == "DONE", job
    base = P + "/handoffs/" + job["result"]["handoff_id"]
    report = (await client.get(base + "/files/s4_report.json")).json()
    assert report["quality"][0]["specialized_handoff"]["mode"] == "DOUBLE_REVIEW_ONLY"
    rows = await client.get(base + "/files/verified_annotations.jsonl")
    assert len(json.loads(rows.text)["dual_signatures"]) == 2
    assert (await client.get(base + "/archive.zip")).status_code == 200
