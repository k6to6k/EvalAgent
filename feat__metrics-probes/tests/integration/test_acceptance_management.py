import hashlib
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.probes.http_api import create_probe_app
from openkb_eval.security import Accounts
from openkb_eval.testing.l1.conftest import ReferenceAdapter

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from change_requests import Changes, Proposal  # noqa: E402
from demo_management_api import DemoTasks  # noqa: E402
from management_service import create_app  # noqa: E402

BASE = "/api/v1/change-requests"
PATH = BASE + "/c/detail"
RECIPE = dict(
    adapter_id="demo-adapter", dataset_ids=["QA-D1"], trigger_level="T0", report_format="markdown"
)


@pytest.fixture
def service(tmp_path):
    keys = {i: secrets.token_hex(32) for i in ("a", "b", "peer", "op", "reader")}
    auth = Accounts(
        [
            dict(
                id=i,
                name=i,
                sha256=hashlib.sha256(key.encode()).hexdigest(),
                role={"b": "security_reviewer", "op": "operator", "reader": "viewer"}.get(
                    i, "reviewer"
                ),
            )
            for i, key in keys.items()
        ]
    )
    headers = {i: {"Authorization": "Bearer " + v} for i, v in keys.items()}
    with ThreadPoolExecutor(max_workers=1) as pool:
        tasks = DemoTasks(pool, ResultStore(tmp_path / "result.db"))
        log = []
        changes = Changes(
            tmp_path / "changes.db", tasks, lambda key, plan: log.append(key) or "receipt"
        )
        changes.register(
            Proposal(
                id="c",
                cycle_id="cy",
                title="合成变更",
                type="rule",
                tested_system="synthetic",
                change={"before": 1, "after": 2},
                reason="合成测试",
                expected_benefit="验证",
                rollback_plan="还原",
                proposed_by={"id": "agent"},
                evidence=[],
                recipe=RECIPE,
            )
        )
        with TestClient(create_app(tasks, auth, changes)) as client:
            yield client, headers, changes, log
        tasks.close()


def test_auth_and_rejection(service):
    c, h, changes, log = service
    assert c.get(PATH, headers={"X-User": "a"}).status_code == 401
    assert c.get(BASE + "/list", headers=h["reader"]).json()["items"][0]["id"] == "c"
    url = BASE + "/c/reject"
    assert c.post(url, headers=h["op"], json={"reason": "x"}).status_code == 403
    assert c.post(url, headers=h["a"], json={"reason": " "}).status_code == 400
    assert (
        c.post(url, headers=h["a"], json={"reason": "不足"}).json()["change_request"]["status"]
        == "rejected"
    )
    assert c.post(BASE + "/c/approve", headers=h["b"], json={}).status_code == 409
    assert c.get("/api/v1/tasks/list", headers=h["reader"]).status_code == 200
    assert c.post("/api/v1/tasks/create", headers=h["reader"], json=RECIPE).status_code == 403
    schema = c.get("/openapi.json", headers=h["a"]).json()
    assert len(schema["paths"]) == 27
    assert "ChangeRequest" in schema["components"]["schemas"]
    assert all(
        "401" in op["responses"] for path in schema["paths"].values() for op in path.values()
    )
    assert "410" in schema["paths"]["/api/v1/files/{file_id}/download"]["get"]["responses"]
    with pytest.raises(ValueError, match="只允许|仅允许"):
        changes.register(top_k(type="model_weights"))


def test_two_reviewers_rollback_retest_archive(service):
    c, h, changes, log = service
    url = BASE + "/c/approve"
    assert c.post(url, headers=h["a"], json={"required_count": 1}).status_code == 400
    assert c.post(url, headers=h["a"], json={}).json()["change_request"]["status"] == "pending"
    assert c.post(url, headers=h["peer"], json={}).status_code == 409
    assert "approve" not in c.get(PATH, headers=h["peer"]).json()["allowed_actions"]
    assert c.get(PATH, headers=h["b"]).json()["review_requirement"]["remaining_count"] == 1
    assert not c.post(url, headers=h["a"], json={}).json()["decision_recorded"]
    assert c.post(url, headers=h["b"], json={}).json()["change_request"]["status"] == "approved"
    revoke = BASE + "/c/revoke"
    reason = {"reason": "恢复配置"}
    assert c.post(revoke, headers=h["op"], json=reason).status_code == 409
    changes.applied("c", "applied-1")
    callback = changes.rollback
    changes.rollback = None
    assert c.post(revoke, headers=h["op"], json=reason).status_code == 503
    changes.rollback = callback
    r = c.post(revoke, headers=h["op"], json=reason)
    assert r.status_code == 200, r.text
    ids = r.json()["verification"]["task_ids"]
    assert (
        c.post(BASE + "/c/retest", headers=h["op"], json=reason).json()["verification"]["task_ids"]
        == ids
    )
    assert c.post(revoke, headers=h["op"], json=reason).status_code == 409
    assert log == ["c"]
    deadline = time.monotonic() + 30
    while c.get(PATH, headers=h["reader"]).json()["verification"]["status"] != "completed":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    path = "/api/v1/tasks/" + ids[0] + "/archive"
    assert c.post(path, headers=h["reader"]).status_code == 403
    assert c.post(path, headers=h["op"]).json()["operator"] == "op"


def test_probe_requires_access_and_operation_tokens():
    backend = ReferenceAdapter(True)
    key = secrets.token_hex(32)
    with TestClient(
        create_probe_app(
            backend.call, backend.http_handshake, bearer=key, operation_token=backend.token
        )
    ) as c:
        assert c.get("/probe/v1/capability").status_code == 401
        c.headers["Authorization"] = "Bearer " + key
        assert c.post("/probe/v1/inject:rollback", json={"cleanup_token": "x"}).status_code == 403
        assert (
            c.post("/probe/v1/retrieve", json={"query": "x", "k": 0}).json()["error"]["code"]
            == 1002
        )
        assert len(c.get("/openapi.json").json()["paths"]) == 6
        assert (
            c.post(
                "/probe/v1/inject",
                json={
                    "auth_token": backend.token,
                    "label": "test",
                    "docs": [{"doc_id_hint": "a", "text": "fixture"}],
                },
            ).json()["error"]["code"]
            == 3001
        )
        assert not backend.active


def top_k(**kwargs):
    data = dict(
        id="low",
        cycle_id="cycle",
        title="检索调整",
        type="top_k",
        tested_system="demo",
        change={"before": 5, "after": 8},
        reason="微调",
        expected_benefit="改善召回",
        rollback_plan={"top_k": 5},
        proposed_by={"id": "agent"},
        evidence=[],
        recipe=RECIPE,
        high_risk=False,
        security_related=False,
        reversible=True,
        expected_impact_pp=0.5,
    )
    return Proposal(**{**data, **kwargs})


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, 0),
        ({"expected_impact_pp": -1}, 1),
        ({"expected_impact_pp": None}, 1),
        ({"reversible": False}, 1),
        ({"security_related": True}, 2),
        ({"high_risk": True}, 2),
        ({"type": "judge_recalibration"}, 2),
        ({"type": "threshold"}, 2),
        ({"type": "batch"}, 2),
        ({"change": {"before": 2, "after": 3, "extra": True}}, 2),
        ({"type": "judge_config", "change": {"timeout_ms": 5000}}, 1),
    ],
)
def test_approval_risk_rules(service, options, expected):
    c, h, changes, _ = service
    changes.auto_top_k = True
    changes.register(top_k(**options))
    data = c.get(BASE + "/low/detail", headers=h["a"]).json()
    assert data["review_requirement"]["required_count"] == expected
    assert data["status"] == ("approved" if not expected else "pending")
    assert not data["approvals"]
    if not expected:
        assert data["history"][0]["decision"] == "automatic"
        assert data["auto_approval"]["observation_cycles"] == 2
        assert data["auto_approval"]["rule"]
        changes.applied("low", "actual-event")
    else:
        with pytest.raises(ValueError):
            changes.applied("low", "premature")


def test_low_risk_manual_default_and_self_approval(service):
    c, h, changes, _ = service
    changes.register(top_k(proposed_by={"id": "a"}))
    uri = BASE + "/low/approve"
    assert c.post(uri, headers=h["a"], json={}).status_code == 403
    assert c.post(uri, headers=h["b"], json={}).json()["change_request"]["status"] == "approved"
    changes.auto_top_k = True
    changes.rollback = None
    changes.register(top_k(id="no_rollback"))
    assert c.get(BASE + "/no_rollback/detail", headers=h["a"]).json()["status"] == "pending"


def test_report_channel_and_expiry(service, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from openkb_eval.report.center import derive, generate
    from tests.integration.test_report_center import seed

    c, h, changes, _ = service
    store = changes.tasks.store
    seed(store, "z", "12-08", status="red")
    r5 = generate(store, "R5", "z")["id"]
    r6 = derive(store, generate(store, "R4", "z")["id"], ["metric_rows/0"])["id"]
    report = "/api/v1/reports/"
    review = report + r6 + "/submit-review"
    assert c.post(review, headers=h["op"]).status_code == 503
    dispatch = Mock(return_value={"accepted": True, "notification_id": "n", "job_id": "job_123"})
    status = Mock(
        return_value={"job_id": "job_123", "status": "failed", "error": {"message": "渠道不可用"}}
    )
    review_status = Mock(return_value=None)
    channels = SimpleNamespace(dispatch=dispatch, status=status, review_status=review_status)
    with TestClient(
        create_app(
            changes.tasks,
            Accounts(
                [
                    dict(
                        id=k,
                        name=k,
                        role="operator",
                        sha256=hashlib.sha256(v["Authorization"][7:].encode()).hexdigest(),
                    )
                    for k, v in h.items()
                    if k in ("op", "a")
                ]
            ),
            changes,
            channels=channels,
        )
    ) as client:
        client.headers.update(h["op"])
        detail_url = report + r5 + "/detail?evidence_id="
        assert (
            client.get(detail_url + "evidence-z").json()["selected_evidence"]["case_id"]
            == "private-case"
        )
        assert client.get(detail_url + "another").status_code == 404
        assert c.get(detail_url + "evidence-z", headers=h["reader"]).status_code == 403
        assert client.get(report + r6 + "/detail?evidence_id=evidence-z").status_code == 404
        assert client.post(review, json={"extra": True}).status_code == 400
        assert client.post(review).json() == {"report_id": r6, "accepted": True}
        assert client.get(report + r6 + "/detail").json()["status"] == "pending_review"
        review_status.return_value = {
            k: dict(reviewer=k, at="2026-12-14T00:00:00Z", status="approved")
            for k in ("business", "legal")
        }
        detail = client.get(report + r6 + "/detail").json()
        assert detail["status"] == "reviewed" and detail["delivery_summary"] == "未发布"
        assert client.get(report + "list?type=R6").json()["items"][0]["status"] == "reviewed"
        assert (
            client.get(report + "overview").json()["by_type"][-1]["latest_report"]["status"]
            == "reviewed"
        )
        assert client.post(report + r5 + "/notify-oncall").status_code == 202
        assert client.get("/api/v1/jobs/job_123/status").json()["error"]["message"] == "渠道不可用"
        status.return_value = {"status": "succeeded", "job_id": "another"}
        assert client.get("/api/v1/jobs/job_123/status").status_code == 503
        dispatch.side_effect = RuntimeError("private")
        failed = client.post(review)
        assert failed.status_code == 503 and "private" not in failed.text
        export = report + r6 + "/export"

        def wait_for_job():
            initial = client.post(export, json={"format": "markdown"})
            assert initial.status_code == 202 and initial.json()["status"] == "queued"
            jid = initial.json()["job_id"]
            url = "/api/v1/jobs/" + jid + "/status"
            assert client.get(url, headers=h["a"]).status_code == 403
            deadline = time.monotonic() + 10
            while True:
                data = client.get(url).json()
                if data["status"] in ("succeeded", "failed"):
                    return data
                assert time.monotonic() < deadline
                time.sleep(0.02)

        job = wait_for_job()
        file_id = job["result"]["file"]["file_id"]
        path = "/api/v1/files/" + file_id + "/download"
        assert client.get(path).content.startswith(b"#")
        assert client.get(path, headers=h["a"]).status_code == 403
        assert 270 < store.export_state(job["job_id"])["expires_at"] - time.time() <= 300
        with store.connect() as db:
            db.execute("UPDATE report_export_jobs SET expires_at=0")
        assert client.get(path).status_code == 410
        monkeypatch.setattr("report_http.render", Mock(side_effect=RuntimeError))
        assert wait_for_job()["error"]["code"] == "EXPORT_FAILED"
