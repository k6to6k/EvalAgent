"""管理平台 API 测试：真实数据库、S5 门禁边界、冻结与隔离处理。

不依赖任何演示业务数据；S5 适配器用可控替身隔离文件证据，
另由真实 s5_samples 材料验证门禁适配器本身。
"""
from __future__ import annotations

import asyncio
import uuid
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import session as db_session
from app.db.session import init_engine
from app.main import app
from app.models.datasets import Dataset
from app.services.dataset_specs import DATASET_SPEC
from app.services import pipeline, platform


@pytest.fixture()
def client():
    import os

    os.environ["OPENKB_WEB_DATABASE_URL"] = f"sqlite+aiosqlite:///file:{uuid.uuid4().hex}?mode=memory&cache=shared"
    for key in ("OPENKB_WEB_LEDGER_PATH", "OPENKB_WEB_PIPELINE_ROOT", "OPENKB_WEB_TRUST_FILE"):
        os.environ.pop(key, None)
    get_settings.cache_clear()
    db_session._engine = None
    db_session._sessionmaker = None
    with TestClient(app) as test_client:
        assert db_session._sessionmaker is not None

        async def seed() -> None:
            async with db_session._sessionmaker() as session:
                session.add(Dataset(
                    dataset_code="QA-D2", version="v1.0.0", name="跨域检索",
                    dimension="quality", track="PUBLIC", group_name="retrieval_qa",
                    total_cases=200, annotated_cases=148, pending_cases=52, is_current=1,
                ))
                await session.commit()

        asyncio.run(seed())
        yield test_client
    asyncio.run(db_session.dispose_engine())
    db_session._engine = None
    db_session._sessionmaker = None


def test_dashboard_uses_real_database(client):
    response = client.get("/api/v1/dashboard")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["metrics"] == {"datasets": 1, "units": 200, "versions": 1, "batches": 0}
    assert data["dimensions"] == {"QA": 200, "SEC": 0}
    assert data["source"] == "management_db"
    assert "不调用 S4 人工标注平台接口" in data["annotation"]["note"]
    assert next(item for item in data["pipeline"] if item["stage"] == "S3")["status"] == "not_connected"
    assert next(item for item in data["pipeline"] if item["stage"] == "S4")["status"] == "not_connected"


def test_dataset_spec_is_v17_and_separate_from_actual_count(client):
    data = client.get("/api/v1/datasets").json()["data"]
    row = data["groups"][0]["items"][0]
    assert row["spec_name"] == "跨域检索集"
    assert row["default_count"] == 200
    assert row["spec_track"] == "PUBLIC"
    assert row["total"] == 200
    detail = client.get("/api/v1/datasets/QA-D2").json()["data"]
    assert detail["spec_ref"] == "OpenKB-Eval 评测集与金标准规范 v1.7 §2"
    assert len(DATASET_SPEC) == 13
    assert sum(item[2] for item in DATASET_SPEC.values()) == 2300
    assert sum(item[3] == "PRIVATE" for item in DATASET_SPEC.values()) == 12
    assert "林业森" in client.get("/").text


def test_dataset_case_metadata_contains_doc_ids(client):
    from app.models.datasets import DatasetCase

    async def seed():
        async with db_session._sessionmaker() as session:
            ds = await platform._dataset(session, "QA-D2")
            session.add(DatasetCase(
                dataset_id=ds.id, case_code="QAD2-0001", question_digest="digest",
                question_preview="不进入 PRIVATE 页面的题面", gold_doc_keys=["doc-public-01"],
                relevance_grades=[3], gold_count=1, difficulty="easy", scenario="跨域",
            ))
            await session.commit()

    asyncio.run(seed())
    data = client.get("/api/v1/datasets/QA-D2/cases").json()["data"]
    assert data["items"][0]["case_id"] == "QAD2-0001"
    assert data["items"][0]["doc_ids"] == ["doc-public-01"]
    filtered = client.get("/api/v1/datasets/QA-D2/cases?difficulty=hard").json()["data"]
    assert filtered["total"] == 0


def test_dataset_create_and_edit(client):
    created = client.post("/api/v1/datasets", json={
        "dataset_code": "QA-D1", "version": "v0.1.0", "name": "基础知识问答",
        "dimension": "quality", "track": "PRIVATE", "group_name": "retrieval_qa",
    })
    assert created.status_code == 201
    assert client.post("/api/v1/datasets", json={
        "dataset_code": "QA-D1", "version": "v0.2.0", "name": "重复编号",
        "dimension": "quality", "track": "PRIVATE", "group_name": "retrieval_qa",
    }).status_code == 409
    updated = client.patch("/api/v1/datasets/QA-D1", json={"name": "基础知识问答（修订）"})
    assert updated.status_code == 200
    assert updated.json()["data"]["name"] == "基础知识问答（修订）"


def test_delivery_rejected_before_validation(client):
    response = client.post("/api/v1/batches/B-2026-12-01/deliver")
    assert response.status_code == 404
    # 未登记/未验证的批次绝不能通过前端构造请求直接写台账。


def test_unvalidated_batch_cannot_be_delivered(client, monkeypatch):
    from app.models.datasets import ProductionBatch

    async def create_batch(session, payload, operator):
        row = ProductionBatch(
            batch_id=payload.batch_id, dataset_code=payload.dataset_code,
            plan_file=payload.plan_file, policy_file=payload.policy_file, operator=operator,
        )
        session.add(row)
        await session.flush()
        return platform.batch_view(row)

    monkeypatch.setattr(platform, "create_batch", create_batch)
    assert client.post("/api/v1/batches", json={
        "batch_id": "B-2026-12-04", "dataset_code": "QA-D2",
        "plan_file": "plan.json", "policy_file": "policy.json",
    }).status_code == 201
    blocked = client.post("/api/v1/batches/B-2026-12-04/deliver")
    assert blocked.status_code == 400
    assert "禁止交付" in blocked.json()["message"]


def test_validation_rejection_and_delivery_gate(client, monkeypatch):
    async def create_batch(session, payload, operator):
        from app.models.datasets import ProductionBatch
        row = ProductionBatch(batch_id=payload.batch_id, dataset_code=payload.dataset_code,
                              plan_file=payload.plan_file, policy_file=payload.policy_file, operator=operator)
        session.add(row)
        await session.flush()
        return platform.batch_view(row)

    monkeypatch.setattr(platform, "create_batch", create_batch)
    created = client.post("/api/v1/batches", json={
        "batch_id": "B-2026-12-01", "dataset_code": "QA-D2",
        "plan_file": "plan.json", "policy_file": "policy.json",
    })
    assert created.status_code == 201

    def rejected_report(*args):
        return {"release_authorized": False, "rejected_count": 2,
                "checks": [{"stage": "S5", "status": "failed", "rejected_count": 2}],
                "reasons": ["S4 证据不完整"], "receipt": {"receipt_id": "S5-B-2026-12-01-test"}}

    monkeypatch.setattr(pipeline, "validate_batch", rejected_report)
    result = client.post("/api/v1/batches/B-2026-12-01/validate")
    assert result.status_code == 200
    assert result.json()["data"]["status"] == "rejected"
    assert result.json()["data"]["can_deliver"] is False
    blocked = client.post("/api/v1/batches/B-2026-12-01/deliver")
    assert blocked.status_code == 400
    assert "禁止交付" in blocked.json()["message"]


def test_quarantine_requires_new_batch_and_is_immutable(client):
    created = client.post("/api/v1/quarantine", json={
        "batch_id": "B-2026-12-01", "dataset_code": "QA-D2",
        "unit_refs": ["QA-D2-0001"], "reason": "标注一致性未达标",
    })
    assert created.status_code == 201
    quarantine_id = created.json()["data"]["quarantine_id"]
    same = client.post(f"/api/v1/quarantine/{quarantine_id}/actions", json={
        "action": "rebatch", "new_batch_id": "B-2026-12-01", "reason": "修复双标冲突",
    })
    assert same.status_code == 400
    fixed = client.post(f"/api/v1/quarantine/{quarantine_id}/actions", json={
        "action": "rebatch", "new_batch_id": "B-2026-12-02", "reason": "修复双标冲突",
    })
    assert fixed.status_code == 200
    assert fixed.json()["data"]["status"] == "rebatch_required"
    repeated = client.post(f"/api/v1/quarantine/{quarantine_id}/actions", json={
        "action": "retire", "reason": "重复处理",
    })
    assert repeated.status_code == 400


def test_batch_id_supports_same_day_sequence(client, monkeypatch):
    """批次编号兼容 B-YYYY-MM-DD 历史格式，并支持同日多批次序号 B-YYYY-MM-DD-NN。"""
    async def create_batch(session, payload, operator):
        from app.models.datasets import ProductionBatch
        row = ProductionBatch(batch_id=payload.batch_id, dataset_code=payload.dataset_code,
                              plan_file=payload.plan_file, policy_file=payload.policy_file, operator=operator)
        session.add(row)
        await session.flush()
        return platform.batch_view(row)

    monkeypatch.setattr(platform, "create_batch", create_batch)
    payload = {"dataset_code": "QA-D2", "plan_file": "plan.json", "policy_file": "policy.json"}
    # 同日两个批次：带序号的新格式与不带序号的历史格式均可登记，互不冲突。
    sequenced = client.post("/api/v1/batches", json={"batch_id": "B-2026-12-01-01", **payload})
    assert sequenced.status_code == 201
    legacy = client.post("/api/v1/batches", json={"batch_id": "B-2026-12-01", **payload})
    assert legacy.status_code == 201
    # 非法格式：一位序号、未零填充日期、多余后缀均被参数校验拒绝
    # （本项目将 RequestValidationError 统一映射为 400 / 业务码 1002）。
    for bad_batch_id in ("B-2026-12-01-1", "B-2026-1-01", "B-2026-12-01-extra", "XB-2026-12-01"):
        rejected = client.post("/api/v1/batches", json={"batch_id": bad_batch_id, **payload})
        assert rejected.status_code == 400, bad_batch_id
        assert rejected.json()["code"] == 1002
    # 隔离重入同样支持同日序号新批次号。
    quarantine = client.post("/api/v1/quarantine", json={
        "batch_id": "B-2026-12-01-01", "dataset_code": "QA-D2",
        "unit_refs": ["QA-D2-0001"], "reason": "标注一致性未达标",
    })
    assert quarantine.status_code == 201
    rebatch = client.post(
        f"/api/v1/quarantine/{quarantine.json()['data']['quarantine_id']}/actions",
        json={"action": "rebatch", "new_batch_id": "B-2026-12-01-02", "reason": "修复双标冲突"},
    )
    assert rebatch.status_code == 200
    assert rebatch.json()["data"]["status"] == "rebatch_required"


UPLOAD_FIELD_FOR = {
    "questions.jsonl": "questions", "gold.jsonl": "gold", "metadata.jsonl": "metadata",
    "provenance.jsonl": "provenance", "validation_report.json": "validation_report",
    "manifest.json": "manifest",
}


@pytest.fixture()
def reset_settings_cache():
    """上传测试改写受控根配置后，结束时恢复 settings 缓存，避免污染后续用例。"""
    yield
    get_settings.cache_clear()


def _prepare_upload_material(tmp_path, monkeypatch, batch_id: str) -> tuple[dict[str, bytes], Path]:
    """用真实 S5 CLI/样例生成交付包字节与 plan/policy，并把受控根指到空目录。"""
    import json
    from openkb_eval.datasets import s5_gate, s5_gate_cli, s5_samples

    sample_work = tmp_path / "sample"
    sample_work.mkdir()
    assert s5_gate_cli.cmd_plan(type("Args", (), {"out": str(sample_work)})()) == 0
    package_dir = tmp_path / "pkg"
    request = s5_gate.ReleaseRequest(
        batch_id=batch_id,
        plan=s5_gate.replace_plan(s5_samples.plan(), delivery_dir=str(package_dir)),
        policy=s5_samples.policy(unimplemented_checks=()),
    )
    s5_gate.write_delivery_package(package_dir, request)
    files = {name: (package_dir / name).read_bytes() for name in s5_gate.DELIVERY_FILES}
    # 计划文件改为指向本次批次的受控交付目录，batch_id 与登记一致。
    plan_data = json.loads((sample_work / "plan.json").read_text(encoding="utf-8"))
    plan_data["batch_id"] = batch_id
    plan_data["delivery_dir"] = f"deliveries/{batch_id}"
    (sample_work / "plan.json").write_text(json.dumps(plan_data, ensure_ascii=False, indent=2), encoding="utf-8")
    root = tmp_path / "pipeline"
    root.mkdir()
    monkeypatch.setenv("OPENKB_WEB_PIPELINE_ROOT", str(root))
    get_settings.cache_clear()
    return files, sample_work


def test_upload_delivery_package_registers_batch(client, tmp_path, monkeypatch, reset_settings_cache):
    batch_id = "B-2026-12-02-01"
    files, sample_work = _prepare_upload_material(tmp_path, monkeypatch, batch_id)
    assert client.post("/api/v1/datasets", json={
        "dataset_code": "QA-D1", "version": "v0.1.0", "name": "事实型知识问答",
        "dimension": "quality", "track": "PUBLIC", "group_name": "retrieval_qa",
    }).status_code == 201
    multipart = [("dataset_code", (None, "QA-D1"))]
    multipart += [(UPLOAD_FIELD_FOR[name], (name, content)) for name, content in files.items()]
    multipart.append(("plan", ("plan.json", (sample_work / "plan.json").read_bytes())))
    multipart.append(("policy", ("policy.json", (sample_work / "policy.json").read_bytes())))
    created = client.post(f"/api/v1/batches/{batch_id}/delivery-package", files=multipart)
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["registered"] is True
    assert data["batch"]["batch_id"] == batch_id
    # 受控目录落盘核对：六文件 + plans/{batch_id}/plan.json。
    root = tmp_path / "pipeline"
    from openkb_eval.datasets import s5_gate
    for name in s5_gate.DELIVERY_FILES:
        assert (root / "deliveries" / batch_id / name).read_bytes() == files[name], name
    assert (root / "plans" / batch_id / "plan.json").is_file()
    listed = client.get("/api/v1/batches")
    assert any(item["batch_id"] == batch_id for item in listed.json()["data"]["items"])


def test_upload_delivery_package_rejects_bad_input(client, tmp_path, monkeypatch, reset_settings_cache):
    batch_id = "B-2026-12-02-02"
    files, sample_work = _prepare_upload_material(tmp_path, monkeypatch, batch_id)
    assert client.post("/api/v1/datasets", json={
        "dataset_code": "QA-D1", "version": "v0.1.0", "name": "事实型知识问答",
        "dimension": "quality", "track": "PUBLIC", "group_name": "retrieval_qa",
    }).status_code == 201
    base = [("dataset_code", (None, "QA-D1"))]
    base += [(UPLOAD_FIELD_FOR[name], (name, content)) for name, content in files.items()]
    # 缺 manifest.json → 拒绝
    incomplete = [item for item in base if item[0] != "manifest"]
    assert client.post(f"/api/v1/batches/{batch_id}/delivery-package", files=incomplete).status_code == 400
    # manifest 与登记批次不一致 → 拒绝
    tampered = files["manifest.json"].replace(batch_id.encode(), b"B-2026-12-02-99")
    mismatched = [item if item[0] != "manifest" else ("manifest", ("manifest.json", tampered)) for item in base]
    assert client.post(f"/api/v1/batches/{batch_id}/delivery-package", files=mismatched).status_code == 400
    # manifest 声明数据集与登记不一致 → 拒绝
    wrong_dataset = [item if item[0] != "dataset_code" else ("dataset_code", (None, "QA-D2")) for item in base]
    assert client.post(f"/api/v1/batches/{batch_id}/delivery-package", files=wrong_dataset).status_code == 400
    # 仅传六文件、不带 plan/policy：落盘成功但不自动登记。
    stored_only = client.post(f"/api/v1/batches/{batch_id}/delivery-package", files=base)
    assert stored_only.status_code == 201
    assert stored_only.json()["data"]["registered"] is False
    assert not any(
        item["batch_id"] == batch_id
        for item in client.get("/api/v1/batches").json()["data"]["items"]
    )


def test_validate_rejection_auto_quarantines(client, monkeypatch):
    async def create_batch(session, payload, operator):
        from app.models.datasets import ProductionBatch
        row = ProductionBatch(batch_id=payload.batch_id, dataset_code=payload.dataset_code,
                              plan_file=payload.plan_file, policy_file=payload.policy_file, operator=operator)
        session.add(row)
        await session.flush()
        return platform.batch_view(row)

    monkeypatch.setattr(platform, "create_batch", create_batch)
    created = client.post("/api/v1/batches", json={
        "batch_id": "B-2026-12-03-01", "dataset_code": "QA-D2",
        "plan_file": "plan.json", "policy_file": "policy.json",
    })
    assert created.status_code == 201

    def rejected_report(*args):
        return {"release_authorized": False, "rejected_count": 2,
                "checks": [{"layer": "unit_id_uniqueness", "status": "failed",
                            "detail": "unit_id 重复：QA-D2-0001 与 QA-D2-0007 重复", "basis": "manifest.json"}],
                "reasons": ["unit_id 唯一性未通过"], "receipt": {}}

    monkeypatch.setattr(pipeline, "validate_batch", rejected_report)
    first = client.post("/api/v1/batches/B-2026-12-03-01/validate")
    assert first.status_code == 200
    assert first.json()["data"]["auto_quarantined"] == 1
    items = client.get("/api/v1/quarantine").json()["data"]["items"]
    auto_rows = [row for row in items if row["operator"] == "pipeline:auto" and row["batch_id"] == "B-2026-12-03-01"]
    assert len(auto_rows) == 1
    assert auto_rows[0]["status"] == "pending"
    assert auto_rows[0]["dataset_id"] == "QA-D2"
    assert "QA-D2-0001" in auto_rows[0]["unit_refs"] and "QA-D2-0007" in auto_rows[0]["unit_refs"]
    assert "unit_id_uniqueness" in auto_rows[0]["reason"]
    # 重复 validate：同批次已有待处理自动隔离记录，幂等不重复创建。
    again = client.post("/api/v1/batches/B-2026-12-03-01/validate")
    assert again.status_code == 200
    items = client.get("/api/v1/quarantine").json()["data"]["items"]
    assert len([row for row in items if row["operator"] == "pipeline:auto" and row["batch_id"] == "B-2026-12-03-01"]) == 1


def test_console_served_by_same_origin(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "OpenKB-Eval 数据集管理平台" in page.text
    assert client.get("/static/app.js").status_code == 200


def test_s5_adapter_real_rejected_material(tmp_path, monkeypatch):
    """用真实 S5 模块和隔离材料验证：没有生产证据时不会给出通过结论。"""
    from openkb_eval.datasets import s5_samples

    root = tmp_path / "pipeline"
    root.mkdir()
    work = tmp_path / "work"
    sample_work = tmp_path / "sample"
    sample_work.mkdir()
    # 通过项目自带 CLI 准备隔离材料，再切到生产信任配置。
    from openkb_eval.datasets import s5_gate, s5_gate_cli
    assert s5_gate_cli.cmd_plan(type("Args", (), {"out": str(sample_work)})()) == 0
    sample_request = s5_gate.ReleaseRequest(batch_id=s5_samples.BATCH, plan=s5_gate.replace_plan(s5_samples.plan(), delivery_dir=str(sample_work / "delivery" / s5_samples.BATCH)), policy=s5_samples.policy(unimplemented_checks=()))
    s5_gate.write_delivery_package(sample_work / "delivery" / s5_samples.BATCH, sample_request)
    # 复制真实六文件到受控目录，生产证据目录保持为空。
    import shutil
    shutil.copytree(sample_work / "delivery" / s5_samples.BATCH, root / "delivery" / s5_samples.BATCH)
    (root / "plan.json").write_text((sample_work / "plan.json").read_text().replace(str(sample_work), str(root)), encoding="utf-8")
    (root / "policy.json").write_text((sample_work / "policy.json").read_text(), encoding="utf-8")
    import json
    trust = {"role": "production", "strategy": s5_samples.MOCK_STRATEGY, "strategy_version": "1.0",
             "signoff_roles": ["s5-signoff"], "issuers": [
                 {"signer": "s3-reviewer", "stage": "s3", "secret_hex": "01" * 32},
                 {"signer": "s4-reviewer", "stage": "s4", "secret_hex": "02" * 32},
                 {"signer": "s5-reviewer", "stage": "s5", "secret_hex": "03" * 32},
             ]}
    trust_file = tmp_path / "trust.json"
    trust_file.write_text(json.dumps(trust), encoding="utf-8")
    monkeypatch.setenv("OPENKB_WEB_PIPELINE_ROOT", str(root))
    monkeypatch.setenv("OPENKB_WEB_GATE_WORKDIR", str(work))
    monkeypatch.setenv("OPENKB_WEB_TRUST_FILE", str(trust_file))
    monkeypatch.setenv("OPENKB_WEB_EVIDENCE_DIR", str(root / "evidence"))
    (root / "evidence").mkdir()
    get_settings.cache_clear()
    # 生产证据目录为空：适配器应保留 S5 的拒绝/阻塞结论，不能当作通过。
    result = pipeline.validate_batch("plan.json", "policy.json", s5_samples.BATCH)
    assert result["validated"] is False
    assert result["release_authorized"] is False
    assert result["rejected_count"] > 0
