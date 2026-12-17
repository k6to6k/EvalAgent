"""Exercise the formal worker with real PostgreSQL and frozen A/B reviews."""

import hmac
import json
from hashlib import sha256
from typing import Any

import pytest
from helpers import login, seed_user
from test_v13_workflow import P, review, source_payload, submit


@pytest.mark.asyncio
async def test_formal_export_requires_finalized_scope_and_preserves_three_counts(historical_api: Any) -> None:
    api = historical_api
    from openkb_s4.worker import run_once

    app, client = api
    users = {name: await seed_user(app, name, [role]) for name, role in
             (("lead", "lead"), ("v", "annotator"), ("a", "annotator"), ("b", "annotator"))}
    headers = await login(client, "lead")
    source = source_payload(8) | {"mode": "formal"}
    for unit in source["units"]:
        unit["source"] = "synthetic"
    source["s3_report"] = {
        "checked": 8, "passed": 8, "failed": 0, "pass_rate": 1.0, "failed_ids": [],
        "unit_results": [{"unit_id": unit["unit_id"], "status": "PASS"} for unit in source["units"]],
        "model_versions": {"nli": "fixture"}, "threshold_version": "t1", "calibration_version": "c1",
        "score_semantics": "calibrated_relevance", "nli_backend": "local", "no_llm_fallback": True,
    }
    original_input = {**source, "batch_id": "FORMAL-RETURNED", "source_revision": "before-r2"}
    original = (await client.post(P + "/imports", headers=headers, json=original_input)).json()["id"]
    original_plan = await client.post(P + "/verification-batches", headers=headers, json={
        "import_id": original, "dataset": "QA-D1", "assignee_ids": [users["v"]],
    })
    assert original_plan.status_code == 201, original_plan.text
    assert (await client.post(P + "/quality-actions", headers=headers, json={
        "batch_id": original_plan.json()["id"], "kind": "RETURN_TO_S2", "reason": "旧批需修回",
    })).status_code == 201
    continuation = P + f"/imports/{original}"
    receipt = await client.put(continuation + "/s2-receipt", headers=headers, json={
        "s2_batch_id": "S2-REPAIR", "s2_source_revision": "repair-r2", "receipt_ref": "evidence:received-repair",
    })
    assert receipt.status_code == 200, receipt.text
    created = await client.post(P + "/imports", headers=headers, json=source)
    assert created.status_code == 201, created.text
    imported = created.json()["id"]
    linked = await client.put(continuation + f"/s2-successors/{imported}", headers=headers)
    assert linked.status_code == 200, linked.text
    params = {"import_id": imported, "dataset": "QA-D1"}
    denied = await client.post(P + "/handoffs", headers=headers, json={"import_id": imported})
    assert denied.json().get("error_code") == "VERIFICATION_EVIDENCE_INCOMPLETE"
    main = await client.post(P + "/verification-batches", headers=headers,
                             json={**params, "assignee_ids": [users["v"]]})
    assert main.status_code == 201, main.text
    observation = await client.post(P + "/observation-batches", headers=headers,
                                    json={**params, "annotator_a": users["a"], "annotator_b": users["b"]})
    assert observation.status_code == 201, observation.text
    obs = observation.json()["id"]
    per_actor = {}
    for name in ("v", "a", "b"):
        headers = await login(client, name)
        tasks = (await client.get(P + f"/me/tasks?import_id={imported}")).json()["items"]
        per_actor[name] = tasks
        for task in tasks:
            outcome = await submit(client, headers, task, {"answer": "独立判断", "reason": "核对原文"})
            assert outcome.status_code == 200, outcome.text
    headers = await login(client, "lead")
    assert (await client.post(P + f"/observation-batches/{obs}/release-review", headers=headers)).status_code == 200
    disputed_id = source["units"][0]["unit_id"]
    for name, tasks in per_actor.items():
        headers = await login(client, name)
        for task in tasks:
            detail = (await client.get(P + f"/assignments/{task['id']}")).json()
            payload = review(detail, wrong=name != "v" and detail["unit_id"] == disputed_id)
            outcome = await submit(client, headers, detail, payload)
            assert outcome.status_code == 200, outcome.text
    headers = await login(client, "lead")
    calculated = await client.post(P + f"/observation-batches/{obs}/observe", headers=headers)
    assert calculated.status_code == 200 and calculated.json()["kappa"] == 1
    task = next(task for task in per_actor["a"] if task["unit_id"] == disputed_id)
    resolved = await client.post(P + "/quality-actions", headers=headers, json={
        "batch_id": obs, "kind": "DISAGREEMENT_REVIEW", "reason": "独立核对原文后保留原题",
        "evidence": {"unit_index_id": task["unit_index_id"], "content_revision": task["content_revision"],
                     "resolution": "KEEP_SOURCE", "reference": "受控核对记录"},
    })
    assert resolved.status_code == 201, resolved.text
    wait = await client.post(P + "/handoffs", headers=headers, json={"import_id": imported})
    assert wait.json()["error_code"] == "S2_COMPARISON_REQUIRED"
    comparison_path = P + f"/imports/{imported}/s2-version-comparisons"
    scope = (await client.get(comparison_path)).json()
    old_units = {item["unit_id"]: item for item in scope["original_units"]}
    for item in scope["items"]:
        match = old_units[item["unit_id"]]
        saved = await client.put(comparison_path + f"/{item['unit_index_id']}", headers=headers, json={
            "previous_unit_id": match["unit_id"], "from_revision": match["content_revision"],
            "to_revision": item["content_revision"], "change_summary": "本题原文未变，按修回范围重新核实",
        })
        assert saved.status_code == 200, saved.text
    annotator = await login(client, "v")
    issue = await client.post(P + "/issues", headers=annotator, json={
        "unit_index_id": task["unit_index_id"], "reason": "复核原文可用性",
    })
    assert issue.status_code == 201, issue.text
    headers = await login(client, "lead")
    closed = await client.post(P + f"/issues/{issue.json()['id']}/resolve", headers=headers, json={
        "reason": "材料已恢复", "evidence": {"reference": "evidence:material-restored"},
    })
    assert closed.status_code == 200, closed.text
    queued = await client.post(P + "/handoffs", headers=headers, json={"import_id": imported})
    assert queued.status_code == 202, queued.text
    assert await run_once(app.state.sessions, app.state.settings)
    job = (await client.get(P + "/jobs/" + queued.json()["job_id"])).json()
    assert job["state"] == "DONE", job
    handoff = (await client.get(P + "/handoffs/" + job["result"]["handoff_id"])).json()
    manifest = handoff["manifest"]
    assert handoff["status"] == "EXPORTED_FORMAL" and manifest["formal_credential"] is True
    assert manifest["snapshot_hash"] == handoff["snapshot_hash"]
    assert manifest["business_batch_id"] == source["batch_id"] and manifest["file_count"] == 7
    assert manifest["manifest_line_count"] == 1
    assert manifest["files"]["s4_report.json"]["line_count"] == 1
    assert (manifest["unit_count"], manifest["sample_count"], manifest["point_count"]) == (8, 8, 16)
    files = P + f"/handoffs/{handoff['id']}/files/"
    report = (await client.get(files + "s4_report.json")).json()
    assert (report["N"], report["n"], report["m"]) == (8, 8, 16)
    assert report["sample_required"] == 8 and report["sample_shortfall"] == 0
    verified = [json.loads(line) for line in (await client.get(files + "verified_annotations.jsonl")).text.splitlines()]
    assert all(record["s3_evidence"]["content_revision"] == record["content_revision"] for record in verified)
    actions = [json.loads(line) for line in (await client.get(files + "quality_actions.jsonl")).text.splitlines()]
    assert len([action for action in actions if action["kind"] == "S2_VERSION_COMPARISON"]) == 8
    receipt_entry = next(action for action in actions if action["kind"] == "S2_RECEIPT")
    assert receipt_entry["original_import_id"] == original and receipt_entry["s2_batch_id"] == "S2-REPAIR"
    closed_issue = next(action for action in actions if action["kind"] == "MATERIAL_ISSUE")
    assert closed_issue["status"] == "RESOLVED" and closed_issue["unit_id"] == task["unit_id"]
    assert closed_issue["resolution"]["evidence"]["reference"] == "evidence:material-restored"
    iaa = [json.loads(line) for line in (await client.get(files + "iaa_records.jsonl")).text.splitlines()]
    assert all(len(row["point_keys"]) == len(row["labels_a"]) == len(row["labels_b"]) == 2 for row in iaa)
    reference = verified[0]["s3_evidence"]["s3_report_ref"]["sha256"]
    base_path = P + f"/handoffs/{handoff['id']}"
    controlled = await client.get(base_path + "/evidence/" + reference)
    assert controlled.status_code == 200 and sha256(controlled.content).hexdigest() == reference
    resolution_digest = closed_issue["resolution_ref"]["sha256"]
    downloaded_resolution = await client.get(base_path + "/evidence/" + resolution_digest)
    assert downloaded_resolution.status_code == 200 and sha256(downloaded_resolution.content).hexdigest() == resolution_digest
    assert (await client.get(base_path + "/evidence/" + "0" * 64)).status_code == 404
    manifest_download = await client.get(files + "s4_handoff_manifest.json")
    assert sha256(manifest_download.content).hexdigest() == handoff["manifest_sha256"]
    destination = "receiver:s5-test"
    sent = await client.post(base_path + "/sent", headers=headers, json={
        "idempotency_key": "dispatch", "snapshot_hash": handoff["snapshot_hash"], "destination_ref": destination,
        "evidence_ref": "evidence:s5-delivery", "evidence_sha256": "a" * 64,
    })
    assert sent.status_code == 200 and sent.json()["status"] == "HANDOFF_SENT"
    token = "isolated-handoff-s5-token"
    app.state.settings.receipt_token = token
    ack = {
        "contract_version": "openkb.s4-s5.v2", "receipt_id": "ack-001",
        "handoff_id": handoff["id"], "snapshot_hash": handoff["snapshot_hash"], "destination_ref": destination,
        "status": "S5_ACK", "reviewer": "S5 合成回执验证员", "reviewed_at": "2026-12-11T12:01:02+08:00",
        "evidence_ref": "evidence:s5-checklist", "evidence_sha256": "b" * 64,
        "manifest_sha256": handoff["manifest_sha256"], "N": 8, "n": 8, "m": 16,
        "checks": dict.fromkeys(("protocol", "inventory_digests", "counts", "final_revisions",
                                 "independent_ab", "kappa_report"), True),
    }
    via_s5 = {"X-S4-Receipt-Token": token}
    wrong = await client.post(base_path + "/receipts", headers=via_s5, json={**ack, "m": 8})
    assert wrong.status_code == 409 and wrong.json()["error_code"] == "RECEIPT_COUNT_MISMATCH"
    received = await client.post(base_path + "/receipts", headers=via_s5, json=ack)
    assert received.status_code == 200 and received.json()["status"] == "S5_ACK"
    finalized = {**ack, "status": "S5_ACCEPTED", "receipt_id": "final-01",
                 "acceptance_evidence_ref": "evidence:s5-seven-layers", "acceptance_evidence_sha256": "c" * 64}
    signature = hmac.digest(token.encode(), json.dumps(finalized, sort_keys=True, ensure_ascii=False,
                            separators=(",", ":")).encode(), "sha256").hex()
    accepted = await client.post(base_path + "/receipts/register", headers=headers,
                                 json={"receipt": finalized, "signature": signature})
    assert accepted.status_code == 200, accepted.text
    entry = (await client.get(base_path)).json()
    assert entry["status"] == "S5_ACCEPTED"
    assert [event["status"] for event in entry["receipts"]] == ["S5_ACK", "S5_ACCEPTED"]
    await login(client, "a")
    assert (await client.get(files + "s4_report.json")).status_code == 403
