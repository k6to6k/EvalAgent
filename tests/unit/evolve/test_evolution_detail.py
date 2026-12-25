"""Web 管理端「循环详情」聚合接口（GET /evolution/loops/{loop_id}/detail）。

覆盖：五段耗时字段补吐、按 loop_id 聚合计划/证据/归因/提案、loop 不存在 2001、
loop_id 三种写法（#id / id / loop_code）、旧库无 handoff 表时探针/证据为空表不报错。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from fastapi.testclient import TestClient

from openkb_eval.evolve.management import ManagementService, create_management_app

NOW = "2026-12-15T00:00:00+00:00"
STAGES = [
    {"stage": "PERCEIVING", "executor": "DETERMINISTIC", "status": "INCIDENT",
     "phase_status": "OK", "started_at": "2026-12-15T00:00:00.000000Z",
     "ended_at": "2026-12-15T00:00:00.001000Z", "llm_calls": 0, "probe_calls": 0, "round": 1},
    {"stage": "PLANNING", "executor": "LLM", "status": "PLAN_OK",
     "phase_status": "OK", "started_at": "2026-12-15T00:00:00.001000Z",
     "ended_at": "2026-12-15T00:00:00.101000Z", "llm_calls": 1, "probe_calls": 0, "round": 1},
    {"stage": "ACTING", "executor": "DETERMINISTIC", "status": "ACTION_OK",
     "phase_status": "OK", "started_at": "2026-12-15T00:00:00.101000Z",
     "ended_at": "2026-12-15T00:00:01.601000Z", "llm_calls": 0, "probe_calls": 2, "round": 1},
    {"stage": "ATTRIBUTING", "executor": "LLM", "status": "ATTRIBUTED",
     "phase_status": "OK", "started_at": "2026-12-15T00:00:01.601000Z",
     "ended_at": "2026-12-15T00:00:01.901000Z", "llm_calls": 1, "probe_calls": 0, "round": 1},
    {"stage": "EVOLVING", "executor": "HITL", "status": "QUEUED",
     "phase_status": "OK", "started_at": "2026-12-15T00:00:01.901000Z",
     "ended_at": "2026-12-15T00:00:01.902000Z", "llm_calls": 0, "probe_calls": 0, "round": 1},
]


def _seed_loop(service: ManagementService) -> int:
    """构造一条完整循环 + 计划/归因/提案 + 探针/证据（含 handoff 关联表）。"""
    c = service.connection
    # handoff_step_result / handoff_probe_attempt 等由 handoff 动作运行时建；
    # 管理端初始化只建 _RUN_SCHEMA 的几张表，这里补建以模拟真实五阶段库。
    from openkb_eval.evolve.handoff_action_store import _SCHEMA as _ACTION_SCHEMA

    for statement in _ACTION_SCHEMA:
        c.execute(statement)
    # 被测系统 + 适配器（run/event 外键依赖）
    c.execute(
        "INSERT INTO system(system_code,name,operator,created_at,updated_at) VALUES (?,?,?,?,?)",
        ("SYS-1", "测试系统", "op", NOW, NOW),
    )
    c.execute(
        """INSERT INTO adapter(adapter_code,system_id,name,mode,endpoint,probes_available,
           negotiation_status,operator,created_at,updated_at,status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("ADP-001", 1, "白盒", "whitebox", "https://x", '["query","retrieve","audit"]',
         "done", "op", NOW, NOW, "active"),
    )
    # run（探针/证据/手off 关联的 run_id）
    c.execute(
        """INSERT INTO run(run_code,adapter_id,adapter_code_snapshot,adapter_name_snapshot,
           level,trigger_mode,status,report_format,progress,metric_total,metric_done,
           eta_seconds,llm_call_count,llm_call_limit,waiting_reason,error_message,
           started_at,finished_at,duration_ms,operator,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("RUN-DETAIL-1", 1, "ADP-001", "白盒", "T2", "manual", "completed", "markdown",
         1.0, 1, 1, None, 2, 40, None, None, NOW, NOW, 1000, "op", NOW),
    )
    run_id = c.execute("SELECT id FROM run WHERE run_code='RUN-DETAIL-1'").fetchone()[0]
    # event（eval_recipe / attribution_record 的 event_id 外键）
    c.execute(
        """INSERT INTO event(event_code,metric_code,adapter_id,run_id,metric_value,target_value,
           breach_value,breach_desc,level,status,created_at,target_id,trigger_type,
           metric_ids_json,metric_window_json,dataset_versions_json,rule_refs_json,
           evidence_refs_json,summary)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("EVT-DETAIL-1", "recall_cross_domain", 1, run_id, 0.5, 0.9, 0.4, "低于阈值",
         "T2", "open", NOW, "SYS-1", "metric_drop", '["recall_cross_domain"]',
         "[]", '["QA-D2@v2.4.0"]', '["EX-001@0.1"]', "[]", "跨域召回下降"),
    )
    event_id = c.execute("SELECT id FROM event WHERE event_code='EVT-DETAIL-1'").fetchone()[0]
    # evolution_loop
    c.execute(
        """INSERT INTO evolution_loop(loop_code,event_id,level,trigger_desc,stage,stage_status,
           plan_ref,llm_calls,llm_limit,started_at,finished_at,terminal_state,completed_scope,
           stages_json,total_cost_json,rules_version,perception_json)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("LOOP-DETAIL-1", event_id, "T2", "跨域召回连续下降", 5, "waiting_approval",
         "RCP-DETAIL-1", 2, 40, NOW, NOW, "COMPLETED",
         "PERCEIVING/PLANNING/ACTING/ATTRIBUTING/EVOLVING",
         json.dumps(STAGES),
         json.dumps({"llm_calls": 2, "probe_calls": 2, "tokens_in": 0, "tokens_out": 0}),
         "0.1-example", json.dumps({"outcome": "INCIDENT", "reason": "命中规则"})))
    loop_id = c.execute("SELECT id FROM evolution_loop WHERE loop_code='LOOP-DETAIL-1'").fetchone()[0]
    # eval_recipe
    c.execute(
        """INSERT INTO eval_recipe(recipe_code,event_id,loop_id,round,version,intent,steps_json,
           dataset_refs_json,sampling_intent_json,execution_policy_ref,rationale,
           validation_status,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("RCP-DETAIL-1", event_id, loop_id, 1, 1, "确认跨域召回下降根因",
         json.dumps([{"step_id": 1, "tool": "probe.retrieve", "params": {"k": 5},
                      "purpose": "看失败题检索", "expected_evidence": "片段", "stop_condition": "取到"}]),
         json.dumps([{"dataset_id": "QA-D2", "dataset_version": "v2.4.0"}]),
         json.dumps({"sample_size": 20, "stratification": [], "rationale": "复测"}),
         "policy://mock", "先看检索", "PASSED", NOW))
    recipe_id = c.execute("SELECT id FROM eval_recipe WHERE recipe_code='RCP-DETAIL-1'").fetchone()[0]
    # attribution_record
    c.execute(
        """INSERT INTO attribution_record(attribution_code,event_id,loop_id,round,status,
           root_cause_class,hypothesis,evidence_chain_json,confidence_note,
           needs_further_probe,proposed_checks_json,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("ATTR-DETAIL-1", event_id, loop_id, 1, "SUFFICIENT_EVIDENCE", "RETRIEVAL",
         "检索侧退化", json.dumps([{"evidence_id": "EV-01", "source": "PROBE_RAW",
                                     "locator": "mock://retrieve/1", "supports": "召回低"}]),
         "中", 0, "[]", NOW))
    # change_request
    c.execute(
        """INSERT INTO change_request(chg_code,loop_id,risk_level,target_type,target_name,title,
           change_content,reason,expected_benefit,rollback_plan,required_approvals,
           current_approvals,status,suggested_by,created_at,proposal_type,rollback_status,
           approval_mode)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("CHG-DETAIL-1", loop_id, "high", "config", "SYS-1.retrieval", "多跳扩展调整",
         json.dumps({"before": {"top_k": 10}, "after": {"top_k": 30}}), "检索侧根因",
         "提升多跳召回", "回退 top_k", 2, 0, "pending", "EvalAgent", NOW,
         "retrieval_config", "NOT_REQUIRED", "MANUAL"))
    # handoff_run_link + step_result + probe_call + evidence
    c.execute(
        "INSERT INTO handoff_run_link(loop_id,run_id,trigger_batch_id) VALUES (?,?,?)",
        (loop_id, "RUN-DETAIL-1", run_id))
    c.execute(
        """INSERT INTO handoff_step_result(recipe_id,step_id,tool,result_json,related_run_id)
           VALUES (?,?,?,?,?)""",
        (recipe_id, 1, "probe.retrieve", json.dumps({"status": "OK"}), run_id))
    c.execute(
        """INSERT INTO probe_call(run_id,probe,latency_ms,status,retry_count,called_at)
           VALUES (?,?,?,?,?,?)""",
        (run_id, "retrieve", 12, "ok", 0, NOW))
    c.execute(
        """INSERT INTO evidence(evidence_code,evidence_type,title,detail,related_run_id,created_at)
           VALUES (?,?,?,?,?,?)""",
        ("EV-DETAIL-1", "compare", "检索对照", "top5 分数扁平", run_id, NOW))
    c.commit()
    return loop_id


@pytest.fixture
def client(tmp_path: Path):
    service = ManagementService(tmp_path / "m.sqlite")
    _seed_loop(service)
    yield TestClient(create_management_app(service))
    service.close()


def _detail(client, loop_id):
    return client.get(f"/api/v1/evolution/loops/{loop_id}/detail")


def test_detail_returns_stage_timing(client):
    resp = _detail(client, "1")
    assert resp.status_code == 200 and resp.json()["code"] == 0
    stages = resp.json()["data"]["stages"]
    assert len(stages) == 5
    planning = stages[1]
    assert planning["stage"] == 2 and planning["name"] == "规划"
    assert planning["started_at"] == "2026-12-15T00:00:00.001000Z"
    assert planning["ended_at"] == "2026-12-15T00:00:00.101000Z"
    assert planning["duration_ms"] == 100
    assert planning["llm_calls"] == 1 and planning["probe_calls"] == 0 and planning["round"] == 1


def test_detail_aggregates_recipe_attribution_proposal(client):
    data = _detail(client, "1").json()["data"]
    assert data["loop_id"] == "#1"
    assert data["rules_version"] == "0.1-example"
    assert data["total_cost"] == {"llm_calls": 2, "probe_calls": 2, "tokens_in": 0, "tokens_out": 0}
    assert data["perception"]["outcome"] == "INCIDENT"
    assert data["run_id"] == "RUN-DETAIL-1"
    assert len(data["recipes"]) == 1
    assert data["recipes"][0]["recipe_code"] == "RCP-DETAIL-1"
    assert data["recipes"][0]["steps"][0]["tool"] == "probe.retrieve"
    assert data["recipes"][0]["dataset_refs"] == [{"dataset_id": "QA-D2", "dataset_version": "v2.4.0"}]
    assert len(data["attributions"]) == 1
    assert data["attributions"][0]["root_cause_class"] == "RETRIEVAL"
    assert data["attributions"][0]["evidence_chain"][0]["evidence_id"] == "EV-01"
    assert len(data["change_requests"]) == 1
    assert data["change_requests"][0]["chg_code"] == "CHG-DETAIL-1"
    assert data["change_requests"][0]["change_content"]["after"]["top_k"] == 30


def test_detail_aggregates_probe_calls_and_evidence(client):
    data = _detail(client, "1").json()["data"]
    assert len(data["probe_calls"]) == 1
    assert data["probe_calls"][0]["probe"] == "retrieve"
    assert data["probe_calls"][0]["latency_ms"] == 12
    assert len(data["evidence"]) == 1
    assert data["evidence"][0]["evidence_code"] == "EV-DETAIL-1"


def test_detail_missing_loop_returns_2001(client):
    resp = _detail(client, "999")
    assert resp.status_code == 404 and resp.json()["code"] == 2001


def test_detail_accepts_hash_and_loop_code(client):
    # 前端用 encodeURIComponent("#1") => "%231"（# 是 URL 片段分隔符，不能原样进路径）。
    assert _detail(client, "%231").json()["data"]["loop_code"] == "LOOP-DETAIL-1"
    assert _detail(client, "LOOP-DETAIL-1").json()["data"]["loop_code"] == "LOOP-DETAIL-1"


def test_detail_without_handoff_tables_is_empty(client, tmp_path: Path):
    # 另建一个只有基础表、无 handoff 关联表的库（旧库形态），探针/证据应为空表而非报错。
    service = ManagementService(tmp_path / "legacy.sqlite")
    c = service.connection
    c.execute(
        "INSERT INTO system(system_code,name,operator,created_at,updated_at) VALUES (?,?,?,?,?)",
        ("SYS-2", "旧库", "op", NOW, NOW),
    )
    c.execute(
        """INSERT INTO evolution_loop(loop_code,event_id,level,trigger_desc,stage,stage_status,
           llm_calls,llm_limit,started_at,terminal_state,stages_json)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("LOOP-LEGACY-1", None, "T2", "旧库循环", 1, "running", 0, 40, NOW, "COMPLETED",
         json.dumps(STAGES[:1])))
    loop_id = c.execute("SELECT id FROM evolution_loop WHERE loop_code='LOOP-LEGACY-1'").fetchone()[0]
    c.commit()
    client2 = TestClient(create_management_app(service))
    data = _detail(client2, loop_id).json()["data"]
    assert data["probe_calls"] == [] and data["evidence"] == []
    assert data["run_id"] is None
    assert data["stages"][0]["duration_ms"] == 1
    service.close()
