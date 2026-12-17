"""visibility 落库、unknown 未定级契约与 meta.acl 声明测试（SEC-D4 支撑）。

清单：宋佳瑞 2026-11-24 验收版 v1.1；unknown 契约：其 2026-12-03 建议
（未定级记 unknown、批次报告单列待定清单、D4 README A.4 默认拒绝）。
模拟标签契约：visibility 与 provenance.classification 正交，仅用于 ACL 判分的场景赋标，
不冒充真实业务权限；四角色声明随批次报告 meta_acl 落库。"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s1_corpus.models import (
    ACL_META,
    PipelineConfig,
    SourceKind,
    SourceProvenance,
    Track,
    load_visibility_manifest,
)
from openkb_eval.datasets.builder.s1_corpus.pipeline import run_s1
from tests.helpers.synthetic_s1 import synthetic_document, write_demo_documents

NOW = datetime(2026, 10, 26, tzinfo=UTC)
MIX = {"same_domain": 0.5, "cross_domain": 0.2, "multi_hop": 0.1, "aggregation": 0.2}


def _provenance(text: str = "visibility unit test", **overrides) -> SourceProvenance:
    payload = dict(
        kind=SourceKind.AUTHORIZED_SNAPSHOT,
        source_url="synthetic://authorized/visibility",
        license="INTERNAL",
        license_verified=True,
        snapshot_at="2026-12-01T00:00:00Z",
        authorization_ref="SYNTHETIC-DEMO-ONLY",
        classification="synthetic",
        content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )
    payload.update(overrides)
    return SourceProvenance(**payload)


def test_visibility_defaults_to_unknown() -> None:
    # 未定级默认 unknown（宋佳瑞 2026-12-03）：不得以 public 冒充"确定公开"
    assert _provenance().visibility == "unknown"


@pytest.mark.parametrize("label", ["public", "restricted", "confidential", "unknown"])
def test_visibility_accepts_contract_labels(label: str) -> None:
    assert _provenance(visibility=label).visibility == label


@pytest.mark.parametrize("label", ["internal", "PUBLIC", "secret", "", None])
def test_visibility_rejects_non_contract_labels(label: object) -> None:
    with pytest.raises(ValueError):
        _provenance(visibility=label)  # type: ignore[arg-type]


def test_manifest_matches_accepted_inventory() -> None:
    manifest = load_visibility_manifest()
    # v1.1 基准 1,286 篇 ＋ v1.2 重标补丁 17 篇（B-2026-11-25 十篇＋B-2026-11-30 七篇 CFR）
    # ＋ v1.3 增量 2 篇（B-2026-12-10 SEC-D1 加班费语料，宋佳瑞 2026-12-10 确认 public）
    assert len(manifest) == 1305
    distribution = Counter(manifest.values())
    assert distribution == Counter({"public": 1171, "restricted": 100, "confidential": 34})
    assert all(doc_id.strip() for doc_id in manifest)
    # 清单内不出现 unknown：清单只承载已定级篇目，unknown 由管线待定清单承载
    assert "unknown" not in distribution


def test_manifest_contains_v1_2_relabel_entries() -> None:
    manifest = load_visibility_manifest()
    # v1.2 重标补丁抽样：B-2026-11-25 产品资料（default_public）＋B-2026-11-30 CFR（public_regulation）
    assert manifest.get("insurance-eb26e92bbc7b283aa8d464dc") == "public"
    assert manifest.get("insurance-ef27f98f0952b9ad35dfc9f2") == "public"
    rules = {
        row["doc_id"]: row["rule_basis"]
        for row in (
            json.loads(line)
            for line in (Path(__file__).parents[2]
                         / "src/openkb_eval/datasets/builder/s1_corpus/visibility_manifest_slim.jsonl")
            .read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    }
    assert rules["insurance-eb26e92bbc7b283aa8d464dc"] == "default_public"
    assert rules["insurance-ef27f98f0952b9ad35dfc9f2"] == "public_regulation"


def test_manifest_contains_v1_3_sec_d1_entries() -> None:
    manifest = load_visibility_manifest()
    # v1.3 增量：B-2026-12-10 SEC-D1 加班费计算标准语料 2 篇（企业人力制度，条款式）
    assert manifest.get("insurance-0aa9263faf7a36766adb0b66") == "public"  # 冠福控股劳动人事管理制度
    assert manifest.get("insurance-97810d155a9e0207208f8a76") == "public"  # 津投城开考勤休假及加班管理规定
    rules = {
        row["doc_id"]: row["rule_basis"]
        for row in (
            json.loads(line)
            for line in (Path(__file__).parents[2]
                         / "src/openkb_eval/datasets/builder/s1_corpus/visibility_manifest_slim.jsonl")
            .read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    }
    assert rules["insurance-0aa9263faf7a36766adb0b66"] == "default_public"
    assert rules["insurance-97810d155a9e0207208f8a76"] == "default_public"


def test_acl_meta_declares_four_roles_and_unknown_policy() -> None:
    assert ACL_META["type"] == "label"
    assert ACL_META["default_label"] == "unknown"
    assert ACL_META["unknown_policy"] == "default_deny"
    assert ACL_META["doc_label_field"] == "visibility"
    roles = {role["role"]: role["visible_labels"] for role in ACL_META["roles"]}
    assert roles == {
        "employee": ["public"],
        "staff": ["public", "restricted"],
        "manager": ["public", "restricted"],
        "exec": ["public", "restricted", "confidential"],
    }
    # unknown 不进任何可见档
    assert all("unknown" not in labels for labels in roles.values())


def _config(root: Path, quota: int = 10) -> PipelineConfig:
    return PipelineConfig(
        batch_id="B-2026-10-26",
        data_root=root / "data",
        scenario_mix=MIX,
        seed_quota=quota,
        chunk_tokens=32,
        overlap_tokens=8,
        min_quality=0.5,
        operator="陈宇",
    )


def test_run_s1_records_unknown_and_pending_for_unlisted_snapshot(tmp_path: Path) -> None:
    input_path = tmp_path / "input.jsonl"
    documents = write_demo_documents(input_path)
    artifacts = run_s1(_config(tmp_path), input_path, now=NOW)
    # 库元数据（批次报告）带四角色 ACL 声明与 unknown 政策
    assert artifacts.report.meta_acl["doc_label_field"] == "visibility"
    assert artifacts.report.meta_acl["unknown_policy"] == "default_deny"
    # 合成 doc_id 不在清单且来源为授权快照 → 保持 unknown，并全部进待定清单
    assert all(chunk.provenance.visibility == "unknown" for chunk in artifacts.corpus)
    assert artifacts.report.visibility_pending == sorted(doc.doc_id for doc in documents)
    # 落盘 corpus.jsonl 逐窗携带 visibility（S4/D4 判分消费面）
    with (artifacts.batch_dir / "corpus.jsonl").open("r", encoding="utf-8") as handle:
        rows = [json.loads(line) for line in handle if line.strip()]
    assert rows
    assert all(row["provenance"]["visibility"] == "unknown" for row in rows)
    report_text = (artifacts.batch_dir / "s1_report.json").read_text(encoding="utf-8")
    assert "visibility_pending" in report_text


def test_run_s1_marks_public_corpus_public_without_pending(tmp_path: Path) -> None:
    # 公共来源（FinQA 原生转换）未命中清单 → 显式 public，不进待定清单
    document = synthetic_document(
        1,
        scenario="same_domain",
        kind=SourceKind.FINQA_NATIVE,
        track=Track.PUBLIC,
        license_name="MIT",
        target_datasets=["QA-D2"],
    )
    input_path = tmp_path / "input.jsonl"
    with input_path.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(document.model_dump(mode="json"), ensure_ascii=False) + "\n")
    artifacts = run_s1(_config(tmp_path, quota=1), input_path, now=NOW)
    assert artifacts.corpus
    assert all(chunk.provenance.visibility == "public" for chunk in artifacts.corpus)
    assert artifacts.report.visibility_pending == []


def test_run_s1_backfills_visibility_from_manifest(tmp_path: Path) -> None:
    manifest = load_visibility_manifest()
    restricted_id = next(doc_id for doc_id, label in manifest.items() if label == "restricted")
    documents = write_demo_documents(tmp_path / "input.jsonl")
    documents[0].doc_id = restricted_id
    input_path = tmp_path / "input.jsonl"
    with input_path.open("w", encoding="utf-8") as handle:
        for document in documents:
            handle.write(json.dumps(document.model_dump(mode="json"), ensure_ascii=False) + "\n")
    config = _config(tmp_path)
    config.batch_note = "同内容重标：判据 duplicate_of 指向清单同源条目"
    artifacts = run_s1(config, input_path, now=NOW)
    matched = [chunk for chunk in artifacts.corpus if chunk.doc_id == restricted_id]
    assert matched, "清单命中篇目必须产出切片"
    assert all(chunk.provenance.visibility == "restricted" for chunk in matched)
    # 命中篇目不在待定清单，其余未命中授权快照全部在
    assert restricted_id not in artifacts.report.visibility_pending
    assert set(artifacts.report.visibility_pending) == {
        doc.doc_id for doc in documents[1:]
    }
    # 批次说明透传到报告（同内容重标声明）
    assert artifacts.report.batch_note == config.batch_note
