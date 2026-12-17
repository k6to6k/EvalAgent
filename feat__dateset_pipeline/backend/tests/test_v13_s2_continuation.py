"""PostgreSQL regression coverage for the S2 return and repair lineage."""

from typing import Any

from helpers import login
from test_v13_cancellation import plan
from test_v13_workflow import P, setup_v13, source_payload


async def test_return_receipt_binds_a_new_batch_and_real_question_versions(historical_api: Any) -> None:
    api = historical_api
    _, client, users, lead, original = await setup_v13(api, count=1)
    old_plan = await plan(client, lead, original, users, "verification")
    returned = await client.post(P + "/quality-actions", headers=lead, json={
        "batch_id": old_plan, "kind": "RETURN_TO_S2", "reason": "实际回退",
    })
    assert returned.status_code == 201, returned.text
    candidate = source_payload(1) | {"batch_id": "REPAIRED", "source_revision": "r2"}
    candidate["units"][0]["question"] += "（修回）"
    new = (await client.post(P + "/imports", headers=lead, json=candidate)).json()["id"]
    base = P + f"/imports/{original}"
    link_path = base + f"/s2-successors/{new}"
    receipt_path = base + "/s2-receipt"
    assert (await client.put(link_path, headers=lead)).json()["error_code"] == "S2_RECEIPT_REQUIRED"
    receipt = {"s2_batch_id": "S2-R042", "s2_source_revision": "repair-r2", "receipt_ref": "evidence:s2-receipt-42"}
    worker = await login(client, "v")
    assert (await client.put(receipt_path, headers=worker, json=receipt)).status_code == 403
    lead = await login(client, "lead")
    saved = await client.put(receipt_path, headers=lead, json=receipt)
    assert saved.status_code == 200, saved.text
    assert (await client.put(receipt_path, headers=lead, json=receipt)).json() == saved.json()
    linked = await client.put(link_path, headers=lead)
    assert linked.status_code == 200, linked.text
    assert (await client.put(link_path, headers=lead)).json() == linked.json()
    assert (await client.put(receipt_path, headers=lead, json={**receipt, "receipt_ref": "different"})).status_code == 409

    comparison_path = P + f"/imports/{new}/s2-version-comparisons"
    versions = (await client.get(comparison_path)).json()
    before, after = versions["original_units"][0], versions["items"][0]
    entry_path = comparison_path + f"/{after['unit_index_id']}"
    comparison = {"previous_unit_id": before["unit_id"], "from_revision": before["content_revision"],
                  "to_revision": after["content_revision"], "change_summary": "明确原题时限条件",
                  "s3_evidence_ref": "evidence:s3-pass", "s4_evidence_ref": "evidence:s4-retest"}
    stale = await client.put(entry_path, headers=lead, json={**comparison, "to_revision": "0" * 64})
    assert stale.json()["error_code"] == "S2_COMPARISON_REVISION_CONFLICT"
    recorded = await client.put(entry_path, headers=lead, json=comparison)
    assert recorded.status_code == 200, recorded.text
    assert (await client.put(entry_path, headers=lead, json=comparison)).json() == recorded.json()
    assert (await client.get(comparison_path)).json()["items"][0]["comparison"]["s4_evidence_ref"] == comparison["s4_evidence_ref"]

    evidence = (await client.get(base + "/return-evidence")).json()
    assert evidence["status"] == "RETURNED_TO_S2"
    assert evidence["batch_identity"]["s2_batch_id"] == receipt["s2_batch_id"]
    assert evidence["s2_continuation"]["receipt"]["receipt_ref"] == receipt["receipt_ref"]
    assert evidence["s2_continuation"]["successors"][0]["comparison_count"] == 1
