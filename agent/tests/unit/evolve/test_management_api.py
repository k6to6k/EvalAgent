"""Web 管理端第一阶段接口：runs / events / evolution（本地 SQLite v1.2）。"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from openkb_eval.evolve.management import ManagementService, create_app
from openkb_eval.evolve.management.common import request_meta

NOW = "2026-12-15T00:00:00+00:00"


def _seed(service: ManagementService) -> None:
    c = service.connection
    c.execute(
        "INSERT INTO system(system_code,name,operator,created_at,updated_at) VALUES (?,?,?,?,?)",
        ("SYS-1", "测试系统", "op", NOW, NOW),
    )
    c.execute(
        """INSERT INTO adapter(adapter_code,system_id,name,mode,endpoint,probes_available,
           negotiation_status,operator,created_at,updated_at,status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("ADP-001", 1, "白盒", "whitebox", "https://x", '["query"]', "done", "op",
         NOW, NOW, "active"),
    )
    c.execute(
        """INSERT INTO adapter(adapter_code,system_id,name,mode,endpoint,probes_available,
           negotiation_status,operator,created_at,updated_at,status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("ADP-PENDING", 1, "协商中", "blackbox", "https://x", '["query"]', "pending", "op",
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


@pytest.fixture
def service(tmp_path: Path):
    svc = ManagementService(tmp_path / "m.sqlite")
    _seed(svc)
    yield svc
    svc.close()


@pytest.fixture
def client(service: ManagementService):
    return create_app(service).test_client()


def _post(client, path, payload, headers=None):
    return client.post(path, json=payload, headers=headers or {})


def test_common_envelope_and_role(client):
    resp = client.get("/api/v1/evolution/loops/current")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["code"] == 0 and body["message"] == "ok" and "request_id" in body
    assert "data" in body
    resp = client.get("/api/v1/events", headers={"X-Role": "admin", "X-Request-Id": "req_x"})
    assert resp.headers["X-Request-Id"] == "req_x"
    assert resp.get_json()["request_id"] == "req_x"
    # 非法角色 1002
    bad = client.get("/api/v1/events", headers={"X-Role": "root"})
    assert bad.status_code == 400 and bad.get_json()["code"] == 1002
    # viewer 不得写
    denied = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T1",
    }, headers={"X-Role": "viewer"})
    assert denied.status_code == 403 and denied.get_json()["code"] == 1004


def test_create_run_validation_and_idempotency(client, service):
    missing = _post(client, "/api/v1/runs", {"adapter_id": "ADP-001", "dataset_ids": [],
                                             "level": "T1"})
    assert missing.status_code == 400 and missing.get_json()["code"] == 1002
    pending = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-PENDING", "dataset_ids": ["QA-D2"], "level": "T1",
    })
    assert pending.status_code == 409 and pending.get_json()["code"] == 2011
    bad_level = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T9",
    })
    assert bad_level.get_json()["code"] == 1002
    unknown = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-404", "dataset_ids": ["QA-D2"], "level": "T1",
    })
    assert unknown.status_code == 404 and unknown.get_json()["code"] == 2001

    first = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T1",
        "report_format": "markdown",
    })
    assert first.status_code == 202
    data = first.get_json()["data"]
    assert data["run_id"].startswith("RUN-") and data["status"] == "queued"
    assert data["scoped_metrics"] == 1 and data["scoped_datasets"] == 1
    # 同适配器同级别 60s 内重复提交 → 幂等返回既有 run_id
    second = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T1",
    })
    assert second.status_code == 202
    assert second.get_json()["data"]["run_id"] == data["run_id"]
    # X-Idempotency-Key 跨级别也返回同一 run
    third = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T1",
    }, headers={"X-Idempotency-Key": "idem-1"})
    assert third.get_json()["data"]["run_id"] == data["run_id"]

    detail = client.get(f"/api/v1/runs/{data['run_id']}").get_json()["data"]
    assert detail["counts"]["total"] == 1
    assert detail["metrics"][0] == {"metric_code": "recall_cross_domain", "state": "queued"}
    assert detail["waiting_reason"]


def test_t2_run_executes_runner_and_exposes_logs(client):
    resp = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T2",
    })
    assert resp.status_code == 202
    data = resp.get_json()["data"]
    run_id = data["run_id"]
    assert data["status"] == "completed"
    detail = client.get(f"/api/v1/runs/{run_id}").get_json()["data"]
    assert detail["status"] == "completed" and detail["progress"] == 1.0
    assert detail["counts"]["completed"] == 1
    assert detail["duration"] is not None
    logs = client.get(f"/api/v1/runs/{run_id}/logs").get_json()["data"]
    assert logs["next_seq"] >= 1
    assert logs["items"][0]["seq"] == 1
    after = logs["next_seq"]
    tail = client.get(f"/api/v1/runs/{run_id}/logs?after_seq={after}").get_json()["data"]
    assert tail["items"] == [] and tail["next_seq"] == after
    warned = client.get(f"/api/v1/runs/{run_id}/logs?only_warning=true&after_seq=0")
    assert all(item["level"] in ("warn", "error") for item in warned.get_json()["data"]["items"])

    current = client.get("/api/v1/runs/current").get_json()["data"]
    assert isinstance(current["runs"], list)
    listing = client.get("/api/v1/runs?mode=manual&time_range=all").get_json()["data"]
    assert listing["total"] == 1 and listing["items"][0]["run_id"] == run_id
    history = client.get("/api/v1/runs/history").get_json()["data"]
    assert history["total"] == 1 and history["items"][0]["run_id"] == run_id
    assert history["items"][0]["duration"] is not None


def test_pause_resume_delete_rules(client):
    run_id = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T1",
    }).get_json()["data"]["run_id"]
    paused = client.post(f"/api/v1/runs/{run_id}/pause")
    assert paused.status_code == 200 and paused.get_json()["data"]["status"] == "paused"
    resumed = client.post(f"/api/v1/runs/{run_id}/resume")
    assert resumed.get_json()["data"]["status"] == "queued"
    # 非 paused 不可恢复
    again = client.post(f"/api/v1/runs/{run_id}/resume")
    assert again.status_code == 409 and again.get_json()["code"] == 2021

    deleted = client.delete(f"/api/v1/runs/{run_id}")
    assert deleted.status_code == 200 and deleted.get_json()["data"]["deleted"] is True
    gone = client.get(f"/api/v1/runs/{run_id}")
    assert gone.status_code == 404 and gone.get_json()["code"] == 2001

    done = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T2",
    }).get_json()["data"]["run_id"]
    # 终态：不可暂停、不可删除
    pause = client.post(f"/api/v1/runs/{done}/pause")
    assert pause.status_code == 409 and pause.get_json()["code"] == 2021
    delete = client.delete(f"/api/v1/runs/{done}")
    assert delete.status_code == 409 and delete.get_json()["code"] == 2022


def test_events_filter_detail_and_close_requires_verification(client, service):
    run_id = _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T2",
    }).get_json()["data"]["run_id"]
    listing = client.get("/api/v1/events?level=T2&status=analyzing").get_json()["data"]
    assert listing["total"] == 1
    item = listing["items"][0]
    assert item["metric_code"] == "recall_cross_domain"
    assert item["breach"]["desc"] and item["metric_name"] == "跨域 recall@5"
    event_id = item["event_id"]

    detail = client.get(f"/api/v1/events/{event_id}").get_json()["data"]
    assert detail["target"] is not None and detail["created_at"]
    assert detail["breach"]["rule"]

    blocked = client.post(f"/api/v1/events/{event_id}/ack", json={"action": "close"})
    assert blocked.status_code == 409 and blocked.get_json()["code"] == 2041
    bad_action = client.post(f"/api/v1/events/{event_id}/ack", json={"action": "open"})
    assert bad_action.status_code == 400 and bad_action.get_json()["code"] == 1002

    c = service.connection
    c.execute("UPDATE event SET verification_run_id = run_id WHERE event_code = ?", (event_id,))
    c.commit()
    assert client.post(f"/api/v1/events/{event_id}/ack", json={"action": "close"}).get_json()["code"] == 2041
    retest_id = c.execute(
        "INSERT INTO run(run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot, "
        "level, trigger_mode, status, created_at) "
        "SELECT ?, adapter_id, adapter_code_snapshot, adapter_name_snapshot, level, "
        "'manual', 'completed', ? FROM run WHERE run_code = ? RETURNING id",
        ("RUN-TEST-RETEST", NOW, run_id),
    ).fetchone()[0]
    c.execute("UPDATE event SET verification_run_id = ? WHERE event_code = ?", (retest_id, event_id))
    c.commit()
    closed = client.post(f"/api/v1/events/{event_id}/ack",
                         json={"action": "close", "note": "证伪窗口已通过"})
    assert closed.status_code == 200 and closed.get_json()["data"]["status"] == "closed"
    after = client.get(f"/api/v1/events/{event_id}").get_json()["data"]
    assert after["status"] == "closed" and after["closed_at"]
    # 重复关闭幂等
    repeat = client.post(f"/api/v1/events/{event_id}/ack", json={"action": "close"})
    assert repeat.status_code == 200 and repeat.get_json()["data"]["status"] == "closed"
    # 非法筛选参数
    assert client.get("/api/v1/events?status=unknown").status_code == 400


def test_evolution_loops_current_list_and_archive(client, service):
    _post(client, "/api/v1/runs", {
        "adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T2",
    })
    current = client.get("/api/v1/evolution/loops/current").get_json()["data"]
    assert current["loop_id"].startswith("#")
    assert current["level"] == "T2"
    assert [s["stage"] for s in current["stages"]] == [1, 2, 3, 4, 5]
    assert all(s["status"] for s in current["stages"])
    assert current["agent_stats"]["llm_budget"] >= 0
    assert "llm_calls" in current["agent_stats"]
    assert current["guardrails"]

    loops = client.get("/api/v1/evolution/loops").get_json()["data"]
    assert loops["total"] == 1 and loops["items"][0]["stages"]

    archive = client.get("/api/v1/evolution/archive").get_json()["data"]
    assert archive["summary"]["total_loops"] == 1
    assert archive["summary"]["closed"] == 0
    assert archive["items"] == []
    assert isinstance(archive["running_tasks"], list)

    # 插入一条档案记录后可见收益结论
    c = service.connection
    loop_id = c.execute("SELECT id FROM evolution_loop LIMIT 1").fetchone()[0]
    c.execute(
        "INSERT INTO evolution_archive(loop_id, verdict, gain_value, gain_unit, "
        "improvement_path, observation_start, observation_end, closed_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (loop_id, "gain_confirmed", 7.0, "pp", "跨域 recall 劣化 → 修复 → 验证通过",
         NOW, NOW, NOW),
    )
    c.commit()
    archive = client.get("/api/v1/evolution/archive").get_json()["data"]
    assert archive["summary"]["closed"] == 1
    assert archive["items"][0]["verdict"] == "收益成立"
    assert archive["items"][0]["gain_pp"] == 7.0


def test_unknown_route_and_pagination_limits(client):
    resp = client.get("/api/v1/not-there")
    assert resp.status_code == 404 and resp.get_json()["code"] == 2001
    resp = client.get("/api/v1/runs?limit=0")
    assert resp.status_code == 400 and resp.get_json()["code"] == 1002
    resp = client.get("/api/v1/runs?limit=201")
    assert resp.get_json()["code"] == 1002
    resp = client.get("/api/v1/runs?offset=-1")
    assert resp.get_json()["code"] == 1002


def test_request_meta_defaults():
    meta = request_meta({})
    assert meta.role == "operator" and meta.can_write and meta.request_id.startswith("req_")
    viewer = request_meta({"x-role": "VIEWER", "x-idempotency-key": "k1"})
    assert viewer.role == "viewer" and not viewer.can_write
    assert viewer.idempotency_key == "k1"


def test_enqueue_deduplicates_across_connections_and_survives_reopen(service):
    barrier = Barrier(2)
    payload = {"adapter_id": "ADP-001", "dataset_ids": ["QA-D2"], "level": "T1"}

    def submit(instance):
        barrier.wait(timeout=5)
        with create_app(instance).test_client() as http:
            result = http.post("/api/v1/runs", json=payload)
            assert result.status_code == 202
            return result.get_json()["data"]["run_id"]

    with ManagementService(service.database) as second, ThreadPoolExecutor(2) as workers:
        first_work = workers.submit(submit, service)
        second_work = workers.submit(submit, second)
        run_id = first_work.result(timeout=10)
        assert second_work.result(timeout=10) == run_id
    with ManagementService(service.database) as restarted:
        http = create_app(restarted).test_client()
        assert http.get("/api/v1/runs").get_json()["data"]["total"] == 1
        assert http.get(f"/api/v1/runs/{run_id}").get_json()["data"]["status"] == "queued"
        assert http.get(f"/api/v1/runs/{run_id}/logs").get_json()["data"]["next_seq"] == 1
