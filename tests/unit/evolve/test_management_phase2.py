"""Web 管理端第二阶段：可信审批、授权回滚、R5 只读投影。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openkb_eval.agent_core.agent_settings import Approver
from openkb_eval.evolve.approval_guard import ApprovalRoster
from openkb_eval.evolve.management import ManagementService, create_management_app

NOW = "2026-12-15T00:00:00+00:00"


@pytest.fixture
def service(tmp_path: Path):
    roster = ApprovalRoster((Approver(name="alice", role="first"),
                             Approver(name="bob", role="second")))
    svc = ManagementService(tmp_path / "p2.sqlite", approval_roster=roster,
                            rollback_dispatcher=lambda actor, proposal, key: f"ROLLBACK-{proposal}")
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
    c.execute(
        """INSERT INTO run(run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot,
           level, trigger_mode, status, report_format, progress, metric_total, metric_done,
           operator, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("RUN-R5-1", 1, "ADP-001", "白盒", "T2", "manual", "completed", "markdown",
         1.0, 1, 1, "op", NOW),
    )
    c.execute(
        """INSERT INTO event(event_code, metric_code, adapter_id, run_id, metric_value,
           target_value, breach_value, breach_desc, level, status, created_at, summary)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("EVT-1", "recall_cross_domain", 1, 1, 0.5, 0.7, -0.2, "低于目标线", "T2", "open",
         NOW, "跨域 recall 下降"),
    )
    c.execute(
        """INSERT INTO evolution_loop(loop_code, event_id, level, trigger_desc, stage,
           stage_status, llm_calls, llm_limit, started_at, stage_progress)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        ("LOOP-1", 1, "T2", "跨域 recall 下降", 5, "waiting_approval", 3, 40, NOW, "{}"),
    )
    c.execute(
        """INSERT INTO attribution_record(attribution_code, event_id, loop_id, round, status,
           root_cause_class, hypothesis, evidence_chain_json, created_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        ("ATTR-1", 1, 1, 1, "SUFFICIENT_EVIDENCE", "RETRIEVAL", "索引配置不一致",
         json.dumps([{"evidence_id": "E1", "evidence_code": "E1", "summary": "证据"}]), NOW),
    )
    c.execute(
        """INSERT INTO evidence(evidence_code, evidence_type, title, detail, related_run_id, created_at)
           VALUES (?,?,?,?,?,?)""",
        ("E1", "metric", "批次指标", "recall 0.5", 1, NOW),
    )
    c.execute(
        """INSERT INTO report(report_code, report_type, title, period, adapter_id, run_id,
           verdict, summary, status, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        ("R5-1", "R5", "跨域召回异常归因", "2026-W50", 1, 1, "closed", "已归因", "published", NOW),
    )
    report_id = c.execute("SELECT id FROM report WHERE report_code='R5-1'").fetchone()[0]
    evidence_id = c.execute("SELECT id FROM evidence WHERE evidence_code='E1'").fetchone()[0]
    c.execute("INSERT INTO report_evidence(report_id, evidence_id, seq) VALUES (?,?,1)",
              (report_id, evidence_id))
    c.execute(
        """INSERT INTO change_request(chg_code, loop_id, attribution_id, risk_level, target_type,
           target_name, title, change_content, reason, expected_benefit, rollback_plan,
           required_approvals, suggested_by, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("CHG-HIGH-1", 1, 1, "high", "config", "索引配置", "统一索引配置",
         json.dumps({"target": "索引", "from": "v1", "to": "v2", "detail": "v1 -> v2"}),
         "证据显示配置不一致", "+5pp", "回退至 v1 配置", 2, "EvalAgent", NOW),
    )
    c.commit()
    yield svc
    svc.close()


@pytest.fixture
def client(service: ManagementService):
    holder = {"who": None}
    app = create_management_app(service, identity=lambda: holder["who"])

    def set_actor(name, role="operator"):
        holder["who"] = (name, role)

    return TestClient(app), set_actor


def test_list_and_detail_change_requests(client):
    http, _ = client
    listing = http.get("/api/v1/change-requests").json()["data"]
    assert listing["pending_count"] == 1
    detail = http.get("/api/v1/change-requests/CHG-HIGH-1").json()["data"]
    assert detail["change"]["detail"] == "v1 -> v2"
    assert detail["rollback_plan"] == "回退至 v1 配置"
    assert http.get("/api/v1/change-requests/NOPE").json()["code"] == 2001


def test_approval_requires_host_identity_and_lifecycle(client):
    http, set_actor = client
    # 客户端自报身份头不作为审批人；无宿主身份返回 1003
    denied = http.post("/api/v1/change-requests/CHG-HIGH-1/approve",
                       json={"approver_role": "first"}, headers={"X-User": "alice"})
    assert denied.status_code == 401 and denied.json()["code"] == 1003
    set_actor("alice")
    unknown = http.post("/api/v1/change-requests/CHG-HIGH-1/approve", json={})
    # 没有可核验的提案生命周期时拒绝审批
    assert unknown.json()["code"] == 2021


def test_rollback_requires_authorized_dispatcher(client, service):
    http, set_actor = client
    set_actor("alice")
    # 没有归档提案的回滚方案
    no_plan = http.post("/api/v1/evolution/loops/LOOP-1/rollback", json={})
    assert no_plan.status_code == 409 and no_plan.json()["code"] == 2042
    c = service.connection
    c.execute(
        """INSERT INTO evolution_archive(loop_id, proposal_id, verdict, improvement_path,
           observation_start, observation_end, closed_at)
           VALUES (?,?,?,?,?,?,?)""",
        (1, 1, "gain_confirmed", "索引修复", NOW, NOW, NOW),
    )
    c.execute("UPDATE change_request SET status = 'CONFIRMED' WHERE chg_code = 'CHG-HIGH-1'")
    c.commit()
    accepted = http.post("/api/v1/evolution/loops/LOOP-1/rollback", json={})
    assert accepted.status_code == 202
    assert accepted.json()["data"]["rollback_run_id"] == "ROLLBACK-CHG-HIGH-1"
    # 未注入执行器时不接受回滚
    bare = ManagementService(service.database.with_name("bare.sqlite"))
    bare.close()
    assert bare._rollback_dispatcher is None


def test_reports_projection_and_evidence(client):
    http, _ = client
    summary = http.get("/api/v1/reports/summary").json()["data"]
    assert {item["type"] for item in summary["items"]} >= {"R1", "R2", "R3", "R4", "R5", "R6"}
    r5 = next(item for item in summary["items"] if item["type"] == "R5")
    assert r5["total"] == 1 and r5["latest"]["report_id"] == "R5-1"
    listing = http.get("/api/v1/reports?type=R5").json()["data"]
    assert listing["total"] == 1
    detail = http.get("/api/v1/reports/R5-1").json()["data"]
    assert detail["type"] == "R5" and detail["phenomenon"] == "跨域 recall 下降"
    assert detail["evidence_chain"] == [{"id": "E1", "desc": "metric"}]
    assert detail["root_cause"]["class"] == "retrieval"
    assert detail["root_cause"]["detail"] == "索引配置不一致"
    evidence = http.get("/api/v1/reports/R5-1/evidence/E1").json()["data"]
    assert evidence["id"] == "E1" and evidence["kind"] == "metric"
    assert http.get("/api/v1/reports/NOPE").json()["code"] == 2001
    assert http.get("/api/v1/reports/R5-1/evidence/NOPE").json()["code"] == 2001
