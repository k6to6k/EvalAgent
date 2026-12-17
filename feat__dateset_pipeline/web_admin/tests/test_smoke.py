"""骨架冒烟测试：验证应用可实例化、路由与包络结构正确。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def _lifespan():
    """确保引擎已初始化（与其他测试模块共享进程时可能已被清理）。"""
    with TestClient(app):
        yield


def test_healthz():
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["code"] == 0
    assert "request_id" in body


def test_datasets_list_envelope():
    r = client.get("/api/v1/datasets")
    assert r.status_code == 200
    body = r.json()
    assert body["code"] == 0
    assert "groups" in body["data"]
    # request_id 回显
    assert r.headers.get("X-Request-Id")


def test_corpora_list_envelope():
    r = client.get("/api/v1/corpora")
    assert r.status_code == 200
    body = r.json()
    assert body["code"] == 0
    for k in ("total", "limit", "offset", "items"):
        assert k in body["data"]


def test_request_id_echo():
    r = client.get("/api/v1/datasets", headers={"X-Request-Id": "req_test_1"})
    assert r.headers.get("X-Request-Id") == "req_test_1"
    assert r.json()["request_id"] == "req_test_1"


def test_all_endpoints_mounted():
    paths = {route.path for route in app.routes}
    expected = [
        "/api/v1/datasets",
        "/api/v1/datasets/{dataset_id}",
        "/api/v1/datasets/{dataset_id}/stats",
        "/api/v1/datasets/{dataset_id}/cases",
        "/api/v1/datasets/{dataset_id}/cases/{case_id}",
        "/api/v1/datasets/{dataset_id}/cases/{case_id}/annotate",
        "/api/v1/datasets/{dataset_id}/cases/batch-annotate",
        "/api/v1/datasets/{dataset_id}/changelog",
        "/api/v1/datasets/{dataset_id}/versions",
        "/api/v1/datasets/{dataset_id}/export",
        "/api/v1/corpora",
        "/api/v1/corpora/{corpus_id}",
        "/api/v1/corpora/{corpus_id}/extract-questions",
        "/api/v1/corpora/{corpus_id}/produced",
    ]
    missing = [p for p in expected if p not in paths]
    assert not missing, f"缺失路由: {missing}"
