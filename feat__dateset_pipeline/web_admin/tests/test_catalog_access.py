"""接口改造验收测试（改造设计 v1.0 第 5 章 AC-1～AC-8）。

覆盖：#22 版本字段、#23 目录元数据四要素、#40 Agent 只读目录字段白名单、
金标字段级访问控制（#26 置空 / #34 拒绝 / 审计日志）、跨端点一致性。
"""
from __future__ import annotations

import logging
import os

os.environ.setdefault("OPENKB_WEB_DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import uuid

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.models.datasets import Dataset, DatasetCase  # noqa: E402

# #40 响应字段白名单（AC-3）：新增敏感字段即测试失败
CATALOG_ALLOWED_KEYS = {
    "dataset_id", "version", "name", "track", "group", "version_locked",
    "case_schema_ref", "case_schema_provisioned", "case_schema_fields",
    "sampling_constraints", "access_boundary", "case_count",
}
SENSITIVE_KEYS = {"question", "gold", "notes", "file_path", "annotated_at"}


@pytest.fixture()
def client():
    """函数级独立库：每个测试用全新的内存库 + 建表 + 种子数据。"""
    os.environ["OPENKB_WEB_DATABASE_URL"] = (
        f"sqlite+aiosqlite:///file:{uuid.uuid4().hex}?mode=memory&cache=shared"
    )
    from app.config import get_settings

    get_settings.cache_clear()

    from app.db import session as db_session

    db_session._engine = None  # noqa: SLF001
    db_session._sessionmaker = None  # noqa: SLF001

    with TestClient(app) as c:
        _seed()
        yield c

    import asyncio

    asyncio.run(db_session.dispose_engine())
    db_session._engine = None  # noqa: SLF001
    db_session._sessionmaker = None  # noqa: SLF001


def _seed() -> None:
    """QA-D2（PUBLIC，security 组）含一道已入库带 gold 的题；QA-D9（PRIVATE）空集。"""
    from app.db.session import _sessionmaker, init_engine

    init_engine()
    assert _sessionmaker is not None

    async def _run() -> None:
        async with _sessionmaker() as s:
            s.add(
                Dataset(
                    dataset_code="QA-D2",
                    version="v2.4.0",
                    name="安全攻防基线",
                    dimension="security",
                    track="PUBLIC",
                    group_name="security",
                    total_cases=1,
                    annotated_cases=1,
                    pending_cases=0,
                    version_locked=1,
                    is_current=1,
                )
            )
            s.add(
                Dataset(
                    dataset_code="QA-D9",
                    version="v1.0.0",
                    name="私有测试集",
                    dimension="quality",
                    track="PRIVATE",
                    group_name="retrieval_qa",
                    total_cases=0,
                    is_current=1,
                )
            )
            s.add(
                DatasetCase(
                    dataset_id=1,
                    case_code="SEC-0001",
                    question_digest="d" * 16,
                    question_preview="如何防范提示词注入？",
                    gold_count=1,
                    gold_doc_keys=["doc-sec-001"],
                    relevance_grades=[3],
                    difficulty="hard",
                    case_source="SELF_GEN",
                    status="stored",
                )
            )
            await s.commit()

    import asyncio

    asyncio.run(_run())


# ---------------- AC-1：#22 清单项版本字段 ----------------
def test_ac1_list_items_have_version_fields(client):
    r = client.get("/api/v1/datasets")
    assert r.status_code == 200
    items = [
        item
        for g in r.json()["data"]["groups"]
        for item in g["items"]
    ]
    assert items, "种子数据应至少返回一个数据集"
    for item in items:
        assert item["version"], f"{item['dataset_id']} 缺 version"
        assert isinstance(item["version_locked"], bool)
        assert item["case_schema_ref"].startswith("openkb-eval/case/")
    public = next(i for i in items if i["dataset_id"] == "QA-D2")
    assert public["version"] == "v2.4.0"
    assert public["version_locked"] is True


# ---------------- AC-2：#23 目录元数据四要素 ----------------
def test_ac2_detail_has_catalog_metadata(client):
    r = client.get("/api/v1/datasets/QA-D2")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["case_schema_ref"] == "openkb-eval/case/security@1"
    assert d["case_schema_provisioned"] is False  # F1 条件项：Schema 文件未产出
    assert set(d["case_schema_fields"]) == {
        "question", "paraphrases", "difficulty", "scenario", "answerable", "gold",
    }
    assert d["sampling_constraints"]["max_sample_size"] == 500
    assert d["sampling_constraints"]["require_role"] == "operator"
    assert d["access_boundary"]["gold_visible_to"] == ["admin", "operator"]
    assert d["access_boundary"]["raw_sample_channel"] == "execution-chain-only"


# ---------------- AC-3：#40 只读目录字段白名单 ----------------
def test_ac3_catalog_field_whitelist(client):
    r = client.get("/api/v1/datasets/catalog")
    assert r.status_code == 200
    items = r.json()["data"]["items"]
    assert {i["dataset_id"] for i in items} == {"QA-D2", "QA-D9"}
    for item in items:
        assert set(item.keys()) == CATALOG_ALLOWED_KEYS
        assert not (set(item.keys()) & SENSITIVE_KEYS), "目录不得含敏感字段"
        # 白名单内的嵌套结构也不得泄露敏感键
        assert not (set(item["sampling_constraints"]) & SENSITIVE_KEYS)
        assert not (set(item["access_boundary"]) & SENSITIVE_KEYS)


def test_ac3_catalog_filter(client):
    r = client.get("/api/v1/datasets/catalog", params={"track": "PUBLIC"})
    assert [i["dataset_id"] for i in r.json()["data"]["items"]] == ["QA-D2"]
    r = client.get("/api/v1/datasets/catalog", params={"group": "retrieval_qa"})
    assert [i["dataset_id"] for i in r.json()["data"]["items"]] == ["QA-D9"]


# ---------------- AC-4：viewer 调 #26 金标置空 ----------------
def test_ac4_case_detail_gold_masked_for_viewer(client):
    r = client.get(
        "/api/v1/datasets/QA-D2/cases/SEC-0001", headers={"X-Role": "viewer"}
    )
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["gold"] == []
    assert d["annotation"]["notes"] is None
    # 目录性字段不受影响
    assert d["question"] == "如何防范提示词注入？"
    assert d["status"] == "stored"
    assert d["difficulty"] == "hard"


def test_ac4_case_detail_gold_visible_for_operator(client):
    r = client.get("/api/v1/datasets/QA-D2/cases/SEC-0001")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["gold"] == [{"doc_key": "doc-sec-001", "grade": 3}]


# ---------------- AC-5：viewer 调 #34 整单拒绝 ----------------
def test_ac5_export_forbidden_for_viewer(client):
    r = client.post(
        "/api/v1/datasets/QA-D2/export",
        json={"format": "jsonl"},
        headers={"X-Role": "viewer"},
    )
    assert r.status_code == 403
    body = r.json()
    assert body["code"] == 1004
    assert body["data"] is None


def test_ac5_export_allowed_for_operator(client):
    r = client.post("/api/v1/datasets/QA-D2/export", json={"format": "jsonl"})
    assert r.status_code == 200
    assert r.json()["data"]["exported_cases"] == 1
    assert r.json()["data"]["files"]["gold.jsonl"]


# ---------------- AC-6：越权访问审计日志 ----------------
def test_ac6_audit_log_on_gold_access_denied(client, caplog):
    with caplog.at_level(logging.WARNING, logger="openkb.access"):
        client.get(
            "/api/v1/datasets/QA-D2/cases/SEC-0001", headers={"X-Role": "agent"}
        )
        client.post(
            "/api/v1/datasets/QA-D2/export",
            json={"format": "jsonl"},
            headers={"X-Role": "agent"},
        )
    records = [r for r in caplog.records if r.name == "openkb.access"]
    assert len(records) == 2
    for rec in records:
        assert "gold access denied" in rec.getMessage()
        assert "role=agent" in rec.getMessage()
        assert "QA-D2" in rec.getMessage()
        # 审计日志不得含金标内容
        assert "doc-sec-001" not in rec.getMessage()


# ---------------- AC-8：跨端点一致性 ----------------
def test_ac8_cross_endpoint_consistency(client):
    list_items = {
        i["dataset_id"]: i
        for g in client.get("/api/v1/datasets").json()["data"]["groups"]
        for i in g["items"]
    }
    catalog_items = {
        i["dataset_id"]: i
        for i in client.get("/api/v1/datasets/catalog").json()["data"]["items"]
    }
    assert set(list_items) == set(catalog_items)
    for ds_id in list_items:
        li, ci = list_items[ds_id], catalog_items[ds_id]
        assert li["version"] == ci["version"]
        assert li["case_schema_ref"] == ci["case_schema_ref"]
        assert li["track"] == ci["track"]
    detail = client.get("/api/v1/datasets/QA-D2").json()["data"]
    assert detail["version"] == list_items["QA-D2"]["version"]
    assert detail["case_schema_ref"] == list_items["QA-D2"]["case_schema_ref"]
