"""真实运行提案库投影到管理端：列表、筛选、审批与原因留痕。"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openkb_eval.agent_core.agent_settings import Approver
from openkb_eval.agent_core.models import (
    ApprovalMode,
    ChangeContent,
    ChangeProposal,
    EvidenceRef,
    EvidenceSource,
    ProposalType,
    RiskLevel,
)
from openkb_eval.evolve.approval_guard import ApprovalRoster
from openkb_eval.evolve.management import ManagementService, create_management_app
from openkb_eval.evolve.proposal_store import ProposalSubmission, SqliteProposalStore

NOW = "2026-12-15T00:00:00+00:00"


def _submission(
    run_id: str = "RUN-A1", proposal_id: str = "PROP-1", risk: RiskLevel = RiskLevel.MEDIUM,
) -> ProposalSubmission:
    return ProposalSubmission(
        run_id=run_id,
        round=1,
        target_id="SYS-1",
        recipe_id="RCP-1",
        is_mock=False,
        proposal=ChangeProposal(
            proposal_id=proposal_id,
            incident_ref="INC-1",
            attribution_ref="ATTR-1",
            proposal_type=ProposalType.RETRIEVAL_CONFIG,
            target_component="retrieval",
            change_content=ChangeContent(before={"top_k": 5}, after={"top_k": 8}),
            rationale="跨域召回下降",
            evidence_chain=["EV-1"],
            expected_gain="+5pp",
            rollback_plan="恢复 top_k=5",
            risk_level=risk,
            approval_mode=ApprovalMode.MANUAL,
        ),
        evidence=(
            EvidenceRef(
                evidence_id="EV-1", source=EvidenceSource.METRIC_RESULT,
                locator="file:///tmp/ev1.json", supports="召回", produced_by_step=1,
            ),
        ),
    )


@pytest.fixture
def service(tmp_path: Path):
    proposal_db = tmp_path / "proposals.sqlite"
    with SqliteProposalStore(proposal_db) as store:
        store.enqueue([
            _submission("RUN-A1", "PROP-1", risk=RiskLevel.HIGH),
            _submission("RUN-B2", "PROP-2"),
        ])
    roster = ApprovalRoster((Approver(name="alice", role="first"),
                             Approver(name="bob", role="second")))
    svc = ManagementService(
        tmp_path / "console.sqlite", approval_roster=roster, proposal_db=proposal_db,
    )
    yield svc
    svc.close()


def test_lists_and_filters_proposals_from_runtime_db(service: ManagementService):
    listing = service.list_change_requests({}, _meta())
    data = listing.body["data"]
    assert data["source"] == "proposal_db"
    assert data["pending_count"] == 2
    refs = {item["chg_id"] for item in data["items"]}
    assert len(refs) == 2
    filtered = service.list_change_requests({"tested_system": "SYS-1", "cycle_id": "RUN-B2"}, _meta())
    assert [item["cycle_id"] for item in filtered.body["data"]["items"]] == ["RUN-B2"]


def test_approval_updates_proposal_lifecycle(service: ManagementService):
    # 选高风险提案（PROP-1）验证双签；中风险（PROP-2）走单签。
    ref = next(
        item["chg_id"] for item in service.list_change_requests({}, _meta()).body["data"]["items"]
        if item["risk_level"] == "high"
    )
    first = service.approve_change_request(ref, {"note": "同意"}, _meta("alice"))
    assert first.body["data"]["status"] == "partially_approved"
    assert first.body["data"]["review_requirement"]["completed_count"] == 1
    second = service.approve_change_request(ref, {"note": "会签"}, _meta("bob"))
    assert second.body["data"]["status"] == "approved"
    detail = service.get_change_request(ref, _meta())
    assert [item["user"] for item in detail.body["data"]["approvals"]] == ["alice", "bob"]


def test_reject_requires_reason_and_is_reflected(service: ManagementService):
    ref = service.list_change_requests({}, _meta()).body["data"]["items"][0]["chg_id"]
    with pytest.raises(Exception):
        service.reject_change_request(ref, {}, _meta("alice"))
    result = service.reject_change_request(ref, {"reason": "证据不足"}, _meta("alice"))
    assert result.body["data"]["status"] == "rejected"
    assert result.body["data"]["reject_reason"] == "证据不足"


def test_cursor_pagination_is_stable(service: ManagementService):
    first = service.list_change_requests({"limit": "1"}, _meta()).body["data"]
    assert first["has_more"] is True and first["next_cursor"]
    second = service.list_change_requests(
        {"limit": "1", "cursor": first["next_cursor"]}, _meta(),
    ).body["data"]
    assert [item["chg_id"] for item in second["items"]] != [
        item["chg_id"] for item in first["items"]
    ]


def test_http_route_reads_proposal_db(service: ManagementService):
    app = create_management_app(service, identity=lambda: ("alice", "operator"))
    listing = TestClient(app).get("/api/v1/change-requests").json()["data"]
    assert listing["source"] == "proposal_db"
    assert listing["items"]


def _meta(actor: str | None = None):
    from openkb_eval.evolve.management.common import RequestMeta

    meta = RequestMeta()
    meta.user = actor
    return meta
