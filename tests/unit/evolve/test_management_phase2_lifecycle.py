"""End-to-end management approvals on real v1.2 proposal lifecycle records."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from openkb_eval.agent_core.agent_settings import Approver
from openkb_eval.evolve.approval_guard import ApprovalRoster
from openkb_eval.evolve.management import ManagementService, create_management_app
from openkb_eval.evolve.management.common import RequestMeta

NOW = "2026-12-15T00:00:00+00:00"


def _setup(tmp_path):
    roster = ApprovalRoster((Approver(name="alice", role="first"),
                             Approver(name="bob", role="second")))
    calls = []

    def dispatch(actor, proposal, key):
        calls.append((actor, proposal, key))
        return f"ROLLBACK-{len(calls):04d}"

    svc = ManagementService(tmp_path / "life.sqlite", approval_roster=roster,
                            rollback_dispatcher=dispatch)
    c = svc.connection
    c.execute("INSERT INTO system(system_code,name,operator,created_at,updated_at) VALUES (?,?,?,?,?)",
              ("SYS-1", "测试系统", "op", NOW, NOW))
    c.execute(
        """INSERT INTO adapter(adapter_code,system_id,name,mode,endpoint,probes_available,
           negotiation_status,operator,created_at,updated_at,status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("ADP-001", 1, "白盒", "whitebox", "https://x", '["query"]', "done", "op",
         NOW, NOW, "active"),
    )
    c.execute(
        """INSERT INTO dataset(dataset_code,version,name,dimension,track,group_name,
           total_cases,annotated_cases,pending_cases,leak_check_hits,deleted_cases,
           version_locked,is_current,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("QA-D2", "v2.4.0", "跨域", "quality", "PRIVATE", "retrieval_qa",
         100, 100, 0, 0, 0, 1, 1, NOW, NOW),
    )
    c.execute(
        """INSERT INTO metric_definition(metric_code,name,layer,dimension,formula,
           formula_source,depends_probes,backend_type,trigger_levels,min_sample_size,
           is_trend_only,display_order,is_active)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("recall_cross_domain", "跨域 recall@5", "M1", "quality", "f", "src", "retrieve",
         "deterministic", '["T0","T1","T2","T3"]', 30, 0, 1, 1),
    )
    c.commit()
    meta = RequestMeta(role="operator", user="operator")
    result = svc.create_run({"adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T2"}, meta)
    assert result.http_status == 202
    code = c.execute("SELECT chg_code FROM change_request LIMIT 1").fetchone()[0]
    return svc, code, calls


def test_high_risk_retrieval_partial_signature_and_idempotency(tmp_path):
    svc, code, calls = _setup(tmp_path)
    http = TestClient(create_management_app(svc, identity=lambda: ("alice", "operator")))
    first = http.post(f"/api/v1/change-requests/{code}/approve",
                      json={"approver_role": "first", "note": "同意"})
    assert first.json()["data"]["status"] == "partially_approved"  # 检索配置高风险双签，一签未批
    again = http.post(f"/api/v1/change-requests/{code}/approve",
                      json={"approver_role": "first", "note": "同意"})
    assert again.json()["data"]["status"] == "partially_approved"  # 幂等：同人同决定重放不累计
    assert again.json()["data"]["current_approvals"] == 1
    svc.close()


def test_reject_requires_reason_and_records_actor(tmp_path):
    svc, code, _ = _setup(tmp_path)
    http = TestClient(create_management_app(svc, identity=lambda: ("alice", "operator")))
    missing = http.post(f"/api/v1/change-requests/{code}/reject", json={})
    assert missing.json()["code"] == 1002
    rejected = http.post(f"/api/v1/change-requests/{code}/reject",
                         json={"reason": "证据不足"})
    data = rejected.json()["data"]
    assert data["status"] == "rejected" and data["reject_reason"] == "证据不足"
    assert data["approvals"][0]["user"] == "alice"
    assert http.post(f"/api/v1/change-requests/{code}/approve",
                     json={}).json()["code"] == 2021
    svc.close()


def test_viewer_cannot_decide(tmp_path):
    svc, code, _ = _setup(tmp_path)
    http = TestClient(create_management_app(svc, identity=lambda: ("alice", "viewer")))
    denied = http.post(f"/api/v1/change-requests/{code}/approve", json={})
    assert denied.json()["code"] == 1004
    svc.close()


def test_unconfigured_dispatcher_rejects_rollback(tmp_path):
    svc, code, _ = _setup(tmp_path)
    c = svc.connection
    c.execute(
        """INSERT INTO evolution_archive(loop_id, proposal_id, verdict, improvement_path,
           observation_start, observation_end, closed_at) VALUES (?,?,?,?,?,?,?)""",
        (1, 1, "gain_confirmed", "路径", NOW, NOW, NOW),
    )
    c.execute("UPDATE change_request SET status = 'CONFIRMED' WHERE chg_code = ?", (code,))
    c.commit()
    svc._rollback_dispatcher = None
    http = TestClient(create_management_app(svc, identity=lambda: ("alice", "operator")))
    resp = http.post("/api/v1/evolution/loops/1/rollback", json={})
    assert resp.status_code == 503 and resp.json()["code"] == 3001
    svc.close()
