"""Web 管理端第三阶段：POST /assistant/copilot/chat。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openkb_eval.evolve.management import ManagementService, create_management_app

NOW = "2026-12-15T00:00:00+00:00"


@pytest.fixture
def service(tmp_path: Path):
    svc = ManagementService(tmp_path / "p3.sqlite")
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
        ("recall_cross_domain", "跨域 recall@5", "M1", "quality",
         "命中题数 / 总题数", "gold", "retrieve", "deterministic",
         '["T0","T1","T2","T3"]', 30, 0, 1, 1),
    )
    c.execute(
        """INSERT INTO run(run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot,
           level, trigger_mode, status, report_format, progress, metric_total, metric_done,
           operator, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("RUN-20260928-0087", 1, "ADP-001", "白盒", "T1", "manual", "completed", "markdown",
         1.0, 1, 1, "op", NOW),
    )
    c.execute(
        """INSERT INTO event(event_code, metric_code, adapter_id, run_id, metric_value,
           target_value, breach_value, breach_desc, level, status, created_at, summary)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("EVT-20260929-012", "recall_cross_domain", 1, 1, 0.5, 0.7, -0.2, "低于目标线",
         "T2", "open", NOW, "跨域 recall 下降"),
    )
    c.execute(
        """INSERT INTO change_request(chg_code, risk_level, target_type, target_name, title,
           change_content, reason, expected_benefit, rollback_plan, required_approvals,
           suggested_by, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("CHG-20261028-017", "high", "config", "索引配置", "统一索引配置",
         json.dumps({"detail": "v1 -> v2"}), "证据", "+5pp", "回退 v1", 2, "EvalAgent", NOW),
    )
    c.execute(
        """INSERT INTO report(report_code, report_type, title, period, adapter_id, run_id,
           verdict, summary, status, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        ("R5-20260914-02", "R5", "跨域召回异常归因", "2026-W50", 1, 1, "closed",
         "已归因", "published", NOW),
    )
    c.execute("INSERT INTO management_run_meta(run_id, created_ts) VALUES (1, 0)")
    c.commit()
    yield svc
    svc.close()


@pytest.fixture
def client(service: ManagementService):
    return TestClient(create_management_app(service, identity=lambda: ("reviewer", "operator")))


def _chat(client, message, page_context=None):
    return client.post("/api/v1/assistant/copilot/chat",
                       json={"message": message, "page_context": page_context or {"page": "runs"}})


def test_page_context_and_message_required(client):
    missing_ctx = client.post("/api/v1/assistant/copilot/chat", json={"message": "你好"})
    assert missing_ctx.json()["code"] == 1002
    missing_msg = client.post("/api/v1/assistant/copilot/chat",
                              json={"message": "", "page_context": {"page": "runs"}})
    assert missing_msg.json()["code"] == 1002
    no_page = client.post("/api/v1/assistant/copilot/chat",
                          json={"message": "你好", "page_context": {}})
    assert no_page.json()["code"] == 1002


def test_metric_definition_question(client):
    resp = _chat(client, "跨域 recall 怎么算的",
                 {"page": "metric_detail", "metric_code": "recall_cross_domain"})
    data = resp.json()["data"]
    assert data["intent"] == "metric_definition"
    assert "命中题数 / 总题数" in data["reply"]
    assert data["needs_confirmation"] is False
    assert any(link["path"] == "/metrics" for link in data["links"])


def test_dataset_version_lookup(client):
    resp = _chat(client, "QA-D2 现在是什么版本？",
                 {"page": "metric_detail", "metric_code": "recall_cross_domain"})
    data = resp.json()["data"]
    assert data["intent"] == "lookup"
    assert "v2.4.0" in data["reply"]
    assert "PRIVATE" in data["reply"]


def test_run_event_report_change_lookup(client):
    assert "completed" in _chat(client, "看下 RUN-20260928-0087 状态").json()["data"]["reply"]
    assert "低于目标线" in _chat(client, "EVT-20260929-012").json()["data"]["reply"]
    assert "已归因" in _chat(client, "R5-20260914-02").json()["data"]["reply"]
    data = _chat(client, "CHG-20261028-017 现在什么状态").json()["data"]
    assert "0/2" in data["reply"] and "high" in data["reply"]


def test_unknown_identifier_is_reported_not_faked(client):
    data = _chat(client, "QA-D9 是什么版本").json()["data"]
    assert data["intent"] == "lookup"
    assert "未找到" in data["reply"]


def test_write_commands_require_confirmation(client, service):
    cases = [
        ("启动评测", {"page": "runs", "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T1"},
         "start_run", "/api/v1/runs", "POST"),
        ("把 CHG-20261028-017 批准", {"page": "change_requests"},
         "approve_change", "/api/v1/change-requests/CHG-20261028-017/approve", "POST"),
        ("驳回 CHG-20261028-017", {"page": "change_requests"},
         "reject_change", "/api/v1/change-requests/CHG-20261028-017/reject", "POST"),
        ("回滚 #1", {"page": "evolution"},
         "rollback", "/api/v1/evolution/loops/1/rollback", "POST"),
        ("关闭事件 EVT-20260929-012", {"page": "report_center"},
         "ack_event", "/api/v1/events/EVT-20260929-012/ack", "POST"),
        ("暂停 RUN-20260928-0087", {"page": "runs"},
         "pause_run", "/api/v1/runs/RUN-20260928-0087/pause", "POST"),
        ("删除 RUN-20260928-0087", {"page": "runs"},
         "delete_run", "/api/v1/runs/RUN-20260928-0087", "DELETE"),
        ("把失败用例导出来", {"page": "metric_detail", "metric_code": "recall_cross_domain",
                         "run_id": "RUN-20260928-0087"},
         "export_cases", "/api/v1/metrics/recall_cross_domain/export", "POST"),
    ]
    for message, ctx, intent, endpoint, method in cases:
        data = _chat(client, message, ctx).json()["data"]
        assert data["intent"] == intent, message
        assert data["needs_confirmation"] is True, message
        pending = data["pending_action"]
        assert pending["endpoint"] == endpoint and pending["method"] == method
        assert pending["type"] == intent
    # 助手不能直接提交：业务数据未被改动
    c = service.connection
    assert c.execute("SELECT status FROM change_request WHERE chg_code='CHG-20261028-017'").fetchone()[0] == "pending"
    assert c.execute("SELECT status FROM run WHERE run_code='RUN-20260928-0087'").fetchone()[0] == "completed"
    assert c.execute("SELECT status FROM event WHERE event_code='EVT-20260929-012'").fetchone()[0] == "open"


def test_write_without_required_id_asks_for_it(client):
    data = _chat(client, "帮我回滚", {"page": "evolution"}).json()["data"]
    assert data["intent"] == "rollback"
    assert data["needs_confirmation"] is False
    assert "loop" in data["reply"].lower() or "循环" in data["reply"]


def test_viewer_can_chat_but_cannot_prepare_write(service):
    viewer = TestClient(create_management_app(service, identity=lambda: ("reviewer", "viewer")))
    assert _chat(viewer, "跨域 recall 口径").status_code == 200
    denied = viewer.post("/api/v1/assistant/copilot/chat", headers={"X-Role": "admin"},
                         json={"message": "启动评测", "page_context": {"page": "runs"}})
    assert denied.status_code == 403


def test_identity_workspace_and_route_segments(client, service):
    anonymous = TestClient(create_management_app(service))
    body = {"message": "启动评测", "page_context": {"page": "runs"}}
    assert anonymous.post("/api/v1/assistant/copilot/chat", json=body,
                          headers={"X-User": "reviewer"}).status_code == 401
    assert client.post("/api/v1/assistant/copilot/chat", json=body,
                       headers={"X-Workspace-Id": "2"}).status_code == 403
    other = TestClient(create_management_app(service, prefix="/test/v1",
                       identity=lambda: ("reviewer", "operator")))
    data = other.post("/test/v1/assistant/copilot/chat", json=body).json()["data"]
    assert data["pending_action"]["endpoint"] == "/test/v1/runs"
    assert data["pending_action"]["required_fields"] == ["adapter_id", "dataset_ids", "level"]
    assert _chat(client, "删除批次", {"page": "runs", "run_id": "../events"}).status_code == 400


def test_explicit_identifier_takes_priority_and_no_action_on_negation(client):
    ctx = {"page": "runs", "run_id": "RUN-OTHER"}
    pending = _chat(client, "暂停RUN-20260928-0087", ctx).json()["data"]["pending_action"]
    assert pending["endpoint"] == "/api/v1/runs/RUN-20260928-0087/pause"
    for message in ("不要暂停RUN-20260928-0087", "暂停还是删除RUN-20260928-0087"):
        assert "pending_action" not in _chat(client, message, ctx).json()["data"]


def test_metric_result_is_read_from_visible_run_only(client, service):
    db = service.connection
    db.execute("INSERT INTO run_metric(run_id, metric_code, value, status_light, sample_size, "
               "failed_count, caliber_json, computed_at) VALUES (1, 'recall_cross_domain', "
               "0.7, 'green', 100, 30, '{}', ?)", (NOW,))
    db.commit()
    ctx = {"page": "metric_detail", "metric_code": "recall_cross_domain", "run_id": "RUN-20260928-0087"}
    data = _chat(client, "这批指标结果", ctx).json()["data"]
    assert data["intent"] == "metric_result" and "失败 30" in data["reply"]
    assert "命中题数" in _chat(client, "怎么算", ctx).json()["data"]["reply"]
    db.execute("UPDATE management_run_meta SET deleted_at = ? WHERE run_id = 1", (NOW,))
    db.commit()
    assert "未找到" in _chat(client, "这批指标结果", ctx).json()["data"]["reply"]
    assert "未找到" in _chat(client, "RUN-20260928-0087").json()["data"]["reply"]
