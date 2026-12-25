"""qjh 增强合入后的管理端契约：撤销/复测原因、动作白名单、关单纪律。"""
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
def env(tmp_path: Path):
    roster = ApprovalRoster((Approver(name="alice", role="first"),
                             Approver(name="bob", role="second")))
    calls: list[tuple[str, str, str]] = []

    def dispatch(actor: str, proposal: str, key: str) -> str:
        calls.append((actor, proposal, key))
        return f"RUN-{proposal}-{key.split(':')[0]}"

    svc = ManagementService(
        tmp_path / "qjh.sqlite", approval_roster=roster, rollback_dispatcher=dispatch,
    )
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
        """INSERT INTO run(run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot,
           level, trigger_mode, status, report_format, progress, metric_total, metric_done,
           operator, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("RUN-1", 1, "ADP-001", "白盒", "T2", "manual", "completed", "markdown",
         1.0, 1, 1, "op", NOW),
    )
    c.execute(
        """INSERT INTO evolution_loop(loop_code, event_id, level, trigger_desc, stage,
           stage_status, llm_calls, llm_limit, started_at, stage_progress)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        ("LOOP-1", None, "T2", "跨域 recall 下降", 5, "waiting_approval", 3, 40, NOW, "{}"),
    )
    c.execute(
        """INSERT INTO change_request(chg_code, loop_id, risk_level, target_type,
           target_name, title, change_content, reason, expected_benefit, rollback_plan,
           required_approvals, suggested_by, created_at, status, rollback_status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("CHG-1", 1, "low", "config", "索引配置", "统一索引配置",
         json.dumps({"target": "索引", "from": "v1", "to": "v2"}),
         "证据显示配置不一致", "+5pp", "回退至 v1 配置", 1, "EvalAgent", NOW,
         "VERIFYING", "PENDING"),
    )
    c.commit()
    holder = {"who": None}
    app = create_management_app(svc, identity=lambda: holder["who"])
    client = TestClient(app)

    def act(name: str, role: str = "operator") -> None:
        holder["who"] = (name, role)

    yield svc, client, act, calls
    svc.close()


def test_revoke_requires_reason_and_records_action(env):
    svc, client, act, calls = env
    act("alice")
    missing = client.post("/api/v1/change-requests/CHG-1/revoke", json={})
    assert missing.status_code == 400 and missing.json()["code"] == 1002

    accepted = client.post("/api/v1/change-requests/CHG-1/revoke", json={"reason": "配置回退"})
    assert accepted.status_code == 202
    assert accepted.json()["data"]["run_code"] == "RUN-CHG-1-revoke"
    assert calls == [("alice", "CHG-1", "revoke:CHG-1")]

    detail = client.get("/api/v1/change-requests/CHG-1").json()["data"]
    assert detail["rollback_status"] == "ROLLED_BACK"
    assert detail["allowed_actions"] == ["retest"]
    assert detail["actions"][0]["reason"] == "配置回退"
    assert detail["verification"] is None


def test_retest_requires_successful_revoke(env):
    svc, client, act, _ = env
    act("alice")
    blocked = client.post("/api/v1/change-requests/CHG-1/retest", json={"reason": "复测"})
    assert blocked.status_code == 409 and blocked.json()["code"] in (2021, 2043)

    client.post("/api/v1/change-requests/CHG-1/revoke", json={"reason": "配置回退"})
    accepted = client.post("/api/v1/change-requests/CHG-1/retest", json={"reason": "恢复后复测"})
    assert accepted.status_code == 202
    detail = client.get("/api/v1/change-requests/CHG-1").json()["data"]
    assert detail["verification"]["reason"] == "恢复后复测"
    assert detail["verification"]["run_code"] == "RUN-CHG-1-retest"


def test_revoke_reopens_closed_event(env):
    svc, client, act, _ = env
    c = svc.connection
    c.execute(
        """INSERT INTO event(event_code, metric_code, adapter_id, run_id, metric_value,
           target_value, breach_value, breach_desc, level, status, created_at, summary,
           closed_at, verification_run_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("EVT-1", "recall_cross_domain", 1, 1, 0.5, 0.7, -0.2, "低于目标线", "T2", "closed",
         NOW, "跨域下降", NOW, 1),
    )
    event_id = c.execute("SELECT id FROM event WHERE event_code='EVT-1'").fetchone()[0]
    c.execute("UPDATE evolution_loop SET event_id = ? WHERE loop_code='LOOP-1'", (event_id,))
    c.commit()
    act("alice")
    client.post("/api/v1/change-requests/CHG-1/revoke", json={"reason": "回退"})
    row = c.execute("SELECT status, closed_at, verification_run_id FROM event WHERE id = ?",
                    (event_id,)).fetchone()
    assert tuple(row) == ("analyzing", None, None)


def test_change_actions_require_host_identity(env):
    svc, client, act, calls = env
    denied = client.post("/api/v1/change-requests/CHG-1/revoke", json={"reason": "x"},
                         headers={"X-User": "alice"})
    assert denied.status_code == 401 and denied.json()["code"] == 1003
    assert calls == []
