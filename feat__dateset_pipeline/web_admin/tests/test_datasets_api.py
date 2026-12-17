"""数据集与语料接口集成测试（《接口设计说明书》第 7 章 #22–#39）。

覆盖：清单分组、详情、统计、题目增删改查、标注、批量标注、
版本发布三校验、导出、语料增删查、提取题目边界。
"""
from __future__ import annotations

import os

os.environ.setdefault("OPENKB_WEB_DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import uuid

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.models.datasets import Dataset  # noqa: E402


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

    # 清理，避免跨测试泄漏引擎
    import asyncio

    asyncio.run(db_session.dispose_engine())
    db_session._engine = None  # noqa: SLF001
    db_session._sessionmaker = None  # noqa: SLF001


def _seed() -> None:
    """造一个 PRIVATE 轨（QA-D9）与一个 PUBLIC 轨（QA-D2）当前版本数据集。"""
    from app.db.session import _sessionmaker, init_engine

    init_engine()
    assert _sessionmaker is not None

    async def _run() -> None:
        async with _sessionmaker() as s:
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
                Dataset(
                    dataset_code="QA-D2",
                    version="v2.4.0",
                    name="跨域检索",
                    dimension="quality",
                    track="PUBLIC",
                    group_name="retrieval_qa",
                    total_cases=200,
                    annotated_cases=148,
                    pending_cases=52,
                    is_current=1,
                )
            )
            await s.commit()

    import asyncio

    asyncio.run(_run())


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["code"] == 0


def test_list_datasets_groups(client):
    r = client.get("/api/v1/datasets")
    assert r.status_code == 200
    groups = r.json()["data"]["groups"]
    assert [g["group"] for g in groups] == ["retrieval_qa", "security", "quality"]
    for g in groups:
        assert "dataset_count" in g and "case_count" in g and "items" in g


def test_dataset_not_found(client):
    r = client.get("/api/v1/datasets/NOPE")
    assert r.status_code == 404
    assert r.json()["code"] == 2001


def test_get_private_dataset_detail(client):
    r = client.get("/api/v1/datasets/QA-D9")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["track"] == "PRIVATE"
    assert d["version_locked_reason"] is None
    assert d["version"] == "v1.0.0"


def test_get_public_dataset_detail_locked(client):
    r = client.get("/api/v1/datasets/QA-D2")
    d = r.json()["data"]
    assert d["track"] == "PUBLIC"
    assert d["version_locked_reason"]


def test_stats(client):
    r = client.get("/api/v1/datasets/QA-D2/stats")
    d = r.json()["data"]
    assert d["total"] == 200
    assert d["annotated"] == 148
    assert d["pending_annotation"] == 52
    assert 0 < d["annotation_rate"] < 1


# ---------------- 题目写操作 ----------------
def test_create_case_on_private(client):
    r = client.post(
        "/api/v1/datasets/QA-D9/cases",
        json={"question": "年假天数如何计算？", "difficulty": "medium"},
    )
    assert r.status_code == 200
    case_id = r.json()["data"]["case_id"]
    assert case_id.startswith("QAD")

    # 重复题目指纹 → 1042
    r = client.post(
        "/api/v1/datasets/QA-D9/cases",
        json={"question": "  年假天数如何计算？  "},
    )
    assert r.status_code == 409
    assert r.json()["code"] == 1042


def _mkcase(client, question: str) -> str:
    r = client.post("/api/v1/datasets/QA-D9/cases", json={"question": question})
    assert r.status_code == 200, r.text
    return r.json()["data"]["case_id"]


def test_create_case_on_public_forbidden(client):
    r = client.post(
        "/api/v1/datasets/QA-D2/cases",
        json={"question": "公有轨禁止新增"},
    )
    assert r.status_code == 409
    assert r.json()["code"] == 2031


def test_list_and_get_case(client):
    case_id = _mkcase(client, "列出与详情专用题")
    r = client.get("/api/v1/datasets/QA-D9/cases?status=pending")
    assert r.json()["data"]["total"] >= 1

    r = client.get(f"/api/v1/datasets/QA-D9/cases/{case_id}")
    d = r.json()["data"]
    assert d["case_id"] == case_id
    assert d["status"] == "pending"


def test_annotate_case_flow(client):
    case_id = _mkcase(client, "标注流程专用题")
    r = client.post(
        f"/api/v1/datasets/QA-D9/cases/{case_id}/annotate",
        json={
            "gold": [{"doc_key": "hr-policy-017", "grade": 3}],
            "answerable": "answerable",
            "difficulty": "medium",
        },
    )
    assert r.status_code == 200
    assert r.json()["data"]["ok"] is True

    # 入库后统计更新
    r = client.get("/api/v1/datasets/QA-D9/stats")
    assert r.json()["data"]["annotated"] >= 1


def test_batch_annotate(client):
    # 先造两题
    ids = [_mkcase(client, "批量标注甲"), _mkcase(client, "批量标注乙")]
    r = client.post(
        "/api/v1/datasets/QA-D9/cases/batch-annotate",
        json={
            "items": [
                {
                    "case_id": cid,
                    "annotation": {
                        "gold": [{"doc_key": "d1", "grade": 2}],
                        "answerable": "answerable",
                    },
                }
                for cid in ids
            ]
        },
    )
    assert r.status_code == 200
    assert r.json()["data"]["all_ok"] is True


def test_update_and_retire_case(client):
    case_id = _mkcase(client, "待修订题")
    r = client.patch(
        f"/api/v1/datasets/QA-D9/cases/{case_id}",
        json={"difficulty": "hard", "version": "v1"},
    )
    assert r.status_code == 200

    r = client.delete(f"/api/v1/datasets/QA-D9/cases/{case_id}")
    assert r.json()["data"]["status"] == "deleted"

    r = client.get(f"/api/v1/datasets/QA-D9/cases/{case_id}")
    assert r.json()["data"]["status"] == "deleted"


# ---------------- 版本与导出 ----------------
def test_publish_version_minor(client):
    r = client.post(
        "/api/v1/datasets/QA-D9/versions",
        json={
            "change_type": "minor",
            "cases_add": ["QA-D9-0001"],
            "reason": "扩充",
            "has_double_approval": False,
        },
    )
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["version"] == "v1.1.0"


def test_publish_version_public_forbidden(client):
    r = client.post(
        "/api/v1/datasets/QA-D2/versions",
        json={"change_type": "minor", "cases_retire": ["QA-D2-0001"], "reason": "换血"},
    )
    assert r.status_code == 409
    assert r.json()["code"] == 2031


def test_publish_version_major_needs_double_approval(client):
    r = client.post(
        "/api/v1/datasets/QA-D9/versions",
        json={"change_type": "major", "reason": "改 gold", "has_double_approval": False},
    )
    assert r.status_code == 409
    assert r.json()["code"] == 2034


def test_publish_version_swap_ratio_exceeded(client):
    # 先有 10 条存量，再退役 5 条 → 50% > 20%
    for i in range(10):
        _mkcase(client, f"换血存量题{i}")
    r = client.get("/api/v1/datasets/QA-D9/cases?limit=200")
    ids = [it["case_id"] for it in r.json()["data"]["items"]][:5]
    r = client.post(
        "/api/v1/datasets/QA-D9/versions",
        json={
            "change_type": "minor",
            "cases_retire": ids,
            "reason": "大换血",
            "has_double_approval": True,
        },
    )
    assert r.status_code == 409
    assert r.json()["code"] == 2033


def test_changelog(client):
    client.post(
        "/api/v1/datasets/QA-D9/versions",
        json={"change_type": "minor", "cases_add": ["QA-D9-0001"], "reason": "扩充"},
    )
    r = client.get("/api/v1/datasets/QA-D9/changelog")
    assert r.status_code == 200
    items = r.json()["data"]["items"]
    assert len(items) >= 1
    assert items[0]["version"]


def test_export(client):
    _mkcase(client, "导出专用题")
    r = client.post("/api/v1/datasets/QA-D9/export", json={})
    assert r.status_code == 200
    d = r.json()["data"]
    assert "files" in d and "questions.jsonl" in d["files"]
    assert d["exported_cases"] >= 1


# ---------------- 语料 ----------------
def test_corpus_crud_flow(client):
    r = client.post(
        "/api/v1/corpora",
        json={"name": "SKS 主库", "kind": "business", "doc_count": 128},
    )
    assert r.status_code == 200
    corpus_id = r.json()["data"]["corpus_id"]
    assert corpus_id.startswith("COR-")

    r = client.get("/api/v1/corpora")
    assert r.json()["data"]["total"] >= 1

    r = client.get(f"/api/v1/corpora/{corpus_id}/produced")
    assert r.json()["data"]["produced_questions"] == 0

    r = client.post(
        f"/api/v1/corpora/{corpus_id}/extract-questions",
        json={"target_dataset_id": "NOPE", "count": 10},
    )
    assert r.status_code == 404

    r = client.delete(f"/api/v1/corpora/{corpus_id}")
    assert r.json()["data"]["deleted"] is True


def test_extract_questions_track_mismatch(client):
    # public 语料 → PRIVATE 目标集 → 2035
    r = client.post(
        "/api/v1/corpora",
        json={"name": "公开语料", "kind": "public", "doc_count": 50},
    )
    corpus_id = r.json()["data"]["corpus_id"]
    r = client.post(
        f"/api/v1/corpora/{corpus_id}/extract-questions",
        json={"target_dataset_id": "QA-D9", "count": 10},
    )
    assert r.status_code == 409
    assert r.json()["code"] == 2035


def test_extract_questions_too_small(client):
    r = client.post(
        "/api/v1/corpora",
        json={"name": "小语料", "kind": "business", "doc_count": 5},
    )
    corpus_id = r.json()["data"]["corpus_id"]
    r = client.post(
        f"/api/v1/corpora/{corpus_id}/extract-questions",
        json={"target_dataset_id": "QA-D9", "count": 10},
    )
    assert r.status_code == 409
    assert r.json()["code"] == 2037
