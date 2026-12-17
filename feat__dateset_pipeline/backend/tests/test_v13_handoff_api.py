"""Real worker publishes N/n versioned packages and never fabricates S5 receipt."""
from typing import Any

import pytest
from helpers import login
from test_v13_workflow import P, review, setup_v13, submit


@pytest.mark.asyncio
async def test_full_verification_and_observation_publish_v2_with_real_worker(historical_api: Any) -> None:
    api = historical_api
    from openkb_s4.worker import run_once

    app, client, users, headers, imported = await setup_v13(api, 12)
    obs = await client.post(P + "/observation-batches", headers=headers,
                            json={"import_id": imported, "dataset": "QA-D1", "annotator_a": users["a"], "annotator_b": users["b"]})
    assert obs.status_code == 201, obs.text
    main = await client.post(P + "/verification-batches", headers=headers,
                             json={"import_id": imported, "dataset": "QA-D1", "assignee_ids": [users["v"]]})
    assert main.status_code == 201, main.text
    pending = await client.post(P + "/handoffs", headers=headers, json={"import_id": imported})
    assert pending.status_code == 409
    for name in ("v", "a", "b"):
        headers = await login(client, name)
        tasks = (await client.get(P + "/me/tasks")).json()["items"]
        for task in tasks:
            assert (await submit(client, headers, task, {"answer": "本人独立答案", "reason": "原文核查"})).status_code == 200
        if name == "v":
            for task in tasks:
                detail = (await client.get(P + f"/assignments/{task['id']}")).json()
                assert (await submit(client, headers, detail, review(detail))).status_code == 200
    headers = await login(client, "v")
    main_id = (await client.get(P + "/me/tasks")).json()["items"][0]["id"]
    main_task = (await client.get(P + f"/assignments/{main_id}")).json()
    main_update = {**review(main_task), "reason": "交接前修正主核实说明"}
    main_amended = await submit(client, headers, main_task, main_update,
                                key="main-amended", base=main_task["own_submission_id"])
    assert main_amended.status_code == 200, main_amended.text
    headers = await login(client, "lead")
    assert (await client.post(P + f"/observation-batches/{obs.json()['id']}/release-review", headers=headers)).status_code == 200
    for name in ("a", "b"):
        headers = await login(client, name)
        tasks = (await client.get(P + "/me/tasks")).json()["items"]
        for task in tasks:
            detail = (await client.get(P + f"/assignments/{task['id']}")).json()
            assert (await submit(client, headers, detail, review(detail))).status_code == 200
    headers = await login(client, "a")
    observed_id = (await client.get(P + "/me/tasks")).json()["items"][0]["id"]
    observed_path = P + f"/assignments/{observed_id}"
    observed_task = (await client.get(observed_path)).json()
    obs_update = {**review(observed_task), "reason": "观测复算前补充证据说明"}
    observed_amended = await submit(client, headers, observed_task, obs_update,
                                    key="observation-amended", base=observed_task["own_submission_id"])
    assert observed_amended.status_code == 200, observed_amended.text
    headers = await login(client, "lead")
    response = await client.post(P + f"/observation-batches/{obs.json()['id']}/observe", headers=headers)
    assert response.status_code == 200, response.text
    pair = next(pair for pair in response.json()["pairs"] if pair["unit_id"] == observed_task["unit_id"])
    assert pair["submission_a"]["sha256"] == observed_amended.json()["payload_hash"]
    observed_headers = await login(client, "a")
    locked_task = (await client.get(observed_path)).json()
    assert "观测结果已封存" in locked_task["review_edit_block"]
    late_amendment = await submit(client, observed_headers, observed_task, obs_update, key="after-observe",
                                  base=observed_amended.json()["id"])
    assert late_amendment.status_code == 409 and late_amendment.json()["error_code"] == "REVIEW_EDIT_LOCKED"
    headers = await login(client, "lead")
    response = await client.post(P + "/handoffs", headers=headers, json={"import_id": imported})
    assert response.status_code == 202, response.text
    main_headers = await login(client, "v")
    after_queue = await submit(client, main_headers, main_task, main_update, key="after-queue",
                               base=main_amended.json()["id"])
    assert after_queue.status_code == 409 and after_queue.json()["error_code"] == "REVIEW_EDIT_LOCKED"
    headers = await login(client, "lead")
    assert await run_once(app.state.sessions, app.state.settings)
    job = (await client.get(P + "/jobs/" + response.json()["job_id"])).json()
    assert job["state"] == "DONE", job
    identity = job["result"]["handoff_id"]
    handoff = (await client.get(P + "/handoffs/" + identity)).json()
    assert handoff["manifest"]["unit_count"] == 12
    assert handoff["manifest"]["sample_count"] == 8
    assert handoff["manifest"]["formal_credential"] is False
    file = await client.get(P + f"/handoffs/{identity}/files/verified_annotations.jsonl")
    assert file.status_code == 200 and len(file.text.splitlines()) == 12
    assert main_amended.json()["payload_hash"] in file.text
    evidence = {"idempotency_key": "manual-delivery-1", "snapshot_hash": handoff["snapshot_hash"],
                "destination_ref": "receiver:local-demo", "evidence_ref": "evidence:test-delivery", "evidence_sha256": "a" * 64}
    sent = await client.post(P + f"/handoffs/{identity}/sent", headers=headers, json=evidence)
    assert sent.status_code == 200, sent.text
    again = await client.post(P + f"/handoffs/{identity}/sent", headers=headers, json=evidence)
    assert again.json() == sent.json()
    assert (await client.post(P + f"/handoffs/{identity}/sent", headers=headers, json={**evidence, "evidence_sha256": "b" * 64})).status_code == 409
    calibration = await client.post(P + "/quality-actions", headers=headers,
        json={"batch_id": obs.json()["id"], "kind": "CALIBRATION", "reason": "补充实际口径会记录", "evidence": {"report": "synthetic-calibration"}})
    assert calibration.status_code == 201, calibration.text
    queued_again = await client.post(P + "/handoffs", headers=headers, json={"import_id": imported})
    assert queued_again.status_code == 202
    assert queued_again.json()["job_id"] != response.json()["job_id"]
    assert await run_once(app.state.sessions, app.state.settings)
    regenerated = (await client.get(P + "/jobs/" + queued_again.json()["job_id"])).json()
    assert regenerated["state"] == "DONE", regenerated
    assert regenerated["result"]["handoff_id"] != identity
    returned = await client.post(P + "/quality-actions", headers=headers,
        json={"batch_id": main.json()["id"], "kind": "RETURN_TO_S2", "reason": "发送后复核发现需退回", "evidence": {"report": "synthetic"}})
    assert returned.status_code == 201, returned.text
    assert (await client.post(P + f"/handoffs/{identity}/sent", headers=headers,
        json={**evidence, "idempotency_key": "new-send-after-return"})).status_code == 409
    assert (await client.post(P + f"/handoffs/{identity}/sent", headers=headers, json=evidence)).json() == sent.json()
    await login(client, "a")
    assert (await client.get(P + f"/handoffs/{identity}/files/verified_annotations.jsonl")).status_code in {403, 404}
    assert (await client.post(P + f"/handoffs/{identity}/receipts", json={})).status_code == 403
