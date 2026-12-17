"""Exercise the S5 receipt boundary with real PostgreSQL and controlled objects."""

import hmac
import json
from typing import Any

import pytest
from helpers import login, seed_user
from sqlalchemy import select

from openkb_s4.models import AuditEvent
from openkb_s4.models_handoff_v13 import V13Delivery, V13Handoff
from openkb_s4.models_v13 import V13Import
from openkb_s4.services.content_store import ContentStore

P = "/api/s4/v2"
TOKEN = "isolated-S5-test-secret"
SNAPSHOT = "a" * 64
DESTINATION = "receiver:s5-review"
CHECKS = dict.fromkeys(("protocol", "inventory_digests", "counts", "final_revisions",
                        "independent_ab", "kappa_report"), True)


def _receipt(handoff_id: str, **overrides: Any) -> dict[str, Any]:
    receipt = {"contract_version": "openkb.s4-s5.v2", "receipt_id": "review-01",
               "handoff_id": handoff_id, "snapshot_hash": SNAPSHOT,
               "destination_ref": DESTINATION, "status": "S5_RECEIVED", "reviewer": "S5 审核人",
               "reviewed_at": "2026-12-11T12:01:02+08:00", "evidence_ref": "evidence:received-01",
               "evidence_sha256": "f" * 64}
    return {**receipt, **overrides}


def _signed(receipt: dict[str, Any]) -> dict[str, Any]:
    payload = json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return {"receipt": receipt, "signature": hmac.digest(TOKEN.encode(), payload, "sha256").hex()}


async def _snapshot(app: Any, *, mode: str = "formal", sent: bool = True) -> tuple[str, str]:
    app.state.settings.receipt_token = TOKEN
    creator = await seed_user(app, "receipt-lead", ["lead"])
    store = ContentStore(app.state.settings.data_dir / "controlled")
    manifest = {"contract_version": "openkb.s4-s5.v2", "snapshot_hash": SNAPSHOT,
                "mode": mode, "external_alignment": "ALIGNED" if mode == "formal" else "NOT_ALIGNED",
                "formal_credential": mode == "formal", "unit_count": 2, "sample_count": 1, "point_count": 2}
    async with app.state.sessions() as db, db.begin():
        imported = V13Import(batch_id="RECEIPT-TEST", source_revision="r1", mode=mode,
                             content_hash="b" * 64, source_ref=store.put_json({}), creator_id=creator)
        db.add(imported)
        await db.flush()
        identity = "a3ac2141-611f-46a8-b617-a570f02c20a8"
        ref = store.put_json({**manifest, "handoff_id": identity})
        handoff = V13Handoff(id=identity, import_id=imported.id, creator_id=creator,
                             snapshot_hash=SNAPSHOT, manifest_ref=ref,
                             status=("HANDOFF_SENT" if mode == "formal" else "HANDOFF_SENT_DEMO")
                                    if sent else "S4_READY")
        db.add(handoff)
        await db.flush()
        if sent:
            evidence = {"idempotency_key": "send-01", "snapshot_hash": SNAPSHOT, "destination_ref": DESTINATION,
                        "evidence_ref": "evidence:dispatch-01", "evidence_sha256": "d" * 64}
            evidence_ref = store.put_json(evidence)
            db.add(V13Delivery(handoff_id=identity, actor_id=creator, idempotency_key="send-01",
                               payload_hash=evidence_ref["sha256"], evidence_ref=evidence_ref))
    return identity, ref["sha256"]


def test_callback_and_independent_registration_are_documented() -> None:
    from openkb_s4.main import create_app

    paths = create_app().openapi()["paths"]
    callback = paths[P + "/handoffs/{handoff_id}/receipts"]["post"]
    registration = paths[P + "/handoffs/{handoff_id}/receipts/register"]["post"]
    assert callback["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith("/ReceiptV2")
    assert registration["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith("/ReceiptRegistrationV2")


@pytest.mark.asyncio
async def test_callback_receipt_is_append_only_and_exact_retry_is_idempotent(api: Any) -> None:
    app, client = api
    handoff_id, _ = await _snapshot(app)
    path = f"{P}/handoffs/{handoff_id}/receipts"
    assert (await client.post(path, json={})).status_code == 403
    auth = {"X-S4-Receipt-Token": TOKEN}
    receipt = _receipt(handoff_id)
    received = await client.post(path, headers=auth, json=receipt)
    assert received.status_code == 200, received.text
    assert received.json()["status"] == "S5_RECEIVED"
    retry = await client.post(path, headers=auth, json=dict(reversed(list(receipt.items()))))
    assert retry.json() == received.json()
    conflict = await client.post(path, headers=auth, json={**receipt, "evidence_sha256": "d" * 64})
    assert conflict.status_code == 409
    assert conflict.json()["error_code"] == "RECEIPT_ID_CONFLICT"
    async with app.state.sessions() as db:
        from openkb_s4.models_handoff_v13 import V13Receipt

        events = (await db.scalars(select(V13Receipt))).all()
        assert len(events) == 1
        store = ContentStore(app.state.settings.data_dir / "controlled")
        assert store.read_json(events[0].payload_ref)["receipt"] == receipt
        audit = (await db.scalars(select(AuditEvent).where(AuditEvent.action == "V13_S5_RECEIPT_RECORDED"))).all()
        assert len(audit) == 1
        assert audit[0].actor_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "sent", "destination", "expected"), [
    ("demo", True, DESTINATION, "FORMAL_DELIVERY_REQUIRED"),
    ("formal", False, DESTINATION, "FORMAL_DELIVERY_REQUIRED"),
    ("formal", True, "receiver:elsewhere", "RECEIPT_DESTINATION_MISMATCH"),
])
async def test_receipt_requires_delivery_to_the_actual_formal_destination(
    api: Any, mode: str, sent: bool, destination: str, expected: str,
) -> None:
    app, client = api
    handoff_id, _ = await _snapshot(app, mode=mode, sent=sent)
    response = await client.post(f"{P}/handoffs/{handoff_id}/receipts",
                                 headers={"X-S4-Receipt-Token": TOKEN},
                                 json=_receipt(handoff_id, destination_ref=destination))
    assert response.status_code == 409
    assert response.json()["error_code"] == expected


@pytest.mark.asyncio
async def test_registration_authenticates_the_exact_counterparty_receipt(api: Any) -> None:
    app, client = api
    handoff_id, _ = await _snapshot(app)
    path = f"{P}/handoffs/{handoff_id}/receipts/register"
    receipt = _receipt(handoff_id)
    signed = _signed(receipt)
    assert (await client.post(path, json=signed)).status_code == 401
    await seed_user(app, "receipt-auditor", ["auditor"])
    auditor = await login(client, "receipt-auditor")
    assert (await client.post(path, headers=auditor, json=signed)).status_code == 403
    lead = await login(client, "receipt-lead")
    substituted = {**signed, "receipt": {**receipt, "reviewed_at": "2026-12-11T04:01:02Z"}}
    rejected = await client.post(path, headers=lead, json=substituted)
    assert rejected.status_code == 403
    assert rejected.json()["error_code"] == "RECEIPT_SIGNATURE_INVALID"
    accepted = await client.post(path, headers=lead, json=signed)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "S5_RECEIVED"


@pytest.mark.asyncio
async def test_final_acceptance_requires_a_prior_ack(api: Any) -> None:
    app, client = api
    handoff_id, manifest_hash = await _snapshot(app)
    path = f"{P}/handoffs/{handoff_id}/receipts"
    response = await client.post(path, headers={"X-S4-Receipt-Token": TOKEN}, json=_receipt(
        handoff_id, status="S5_ACCEPTED", manifest_sha256=manifest_hash, N=2, n=1, m=2, checks=CHECKS,
        acceptance_evidence_ref="evidence:seven-layer-01", acceptance_evidence_sha256="c" * 64,
    ))
    assert response.status_code == 409
    assert response.json()["error_code"] == "RECEIPT_TRANSITION_INVALID"


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [
    {"reviewed_at": "2026-12-11T04:01:02"},
    {"evidence_ref": "../../receipt.txt"},
    {"status": "S5_PARTIAL_ACK"},
    {"status": "S5_NACK", "issues": [{"code": "BAD"}]},
    {"status": "S5_ACK", "checks": {"protocol": True}},
])
async def test_authenticated_callback_rejects_invalid_receipt_shape(api: Any, override: dict[str, Any]) -> None:
    app, client = api
    handoff_id, _ = await _snapshot(app)
    response = await client.post(f"{P}/handoffs/{handoff_id}/receipts",
                                 headers={"X-S4-Receipt-Token": TOKEN}, json=_receipt(handoff_id, **override))
    assert response.status_code == 422
