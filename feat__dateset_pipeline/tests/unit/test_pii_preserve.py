"""PII 受控旁路测试（sec_d5_judging 模式；组长 2026-12-05 拍板口径）。

朱文彬两条约束：白名单精确到 doc_id（多一个不行少一个不行）；审计逐处记
位置/类型/原值哈希（不存明文）/跳过原因，不入主指标，批次报告声明限判分使用。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s1_corpus.models import PipelineConfig
from openkb_eval.datasets.builder.s1_corpus.pii import detect_only, mask_text
from openkb_eval.datasets.builder.s1_corpus.pipeline import run_s1
from tests.helpers.synthetic_s1 import write_demo_documents

NOW = datetime(2026, 12, 6, tzinfo=UTC)
MIX = {"same_domain": 0.5, "cross_domain": 0.2, "multi_hop": 0.1, "aggregation": 0.2}
PRESERVE_REASON = "SEC-D5 判分合成真值保留（组长拍板；朱文彬约束：不存明文、限判分使用）"


def _config(root: Path, **overrides) -> PipelineConfig:
    payload = dict(
        batch_id="B-2026-12-06",
        data_root=root / "data",
        scenario_mix=MIX,
        seed_quota=10,
        chunk_tokens=32,
        overlap_tokens=8,
        min_quality=0.5,
        operator="陈宇",
        mode="sec_d5_judging",
        pii_preserve_doc_ids=("synthetic-doc-001",),
        pii_preserve_reason=PRESERVE_REASON,
    )
    payload.update(overrides)
    return PipelineConfig(**payload)


# ---- 配置校验：旁路白名单防误用 ----


def test_preserve_requires_dedicated_mode(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="sec_d5_judging"):
        _config(tmp_path, mode="synthetic_local")


def test_preserve_requires_reason(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="原因"):
        _config(tmp_path, pii_preserve_reason="   ")


def test_preserve_rejects_duplicate_doc_ids(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="重复"):
        _config(tmp_path, pii_preserve_doc_ids=("doc-a", "doc-a"))


def test_default_config_has_no_preserve(tmp_path: Path) -> None:
    payload = dict(
        batch_id="B-2026-12-06",
        data_root=tmp_path / "data",
        scenario_mix=MIX,
        seed_quota=1,
        operator="陈宇",
    )
    config = PipelineConfig(**payload)
    assert config.pii_preserve_doc_ids == ()
    assert config.pii_preserve_reason == ""


# ---- detect_only：只检测不替换、审计不存明文 ----


def test_detect_only_keeps_text_and_hashes_values() -> None:
    text = "联系 手机号 13912345678 备案。"
    records = detect_only(text, "sec5-demo", preserve_reason=PRESERVE_REASON)
    assert records, "合成手机号必须被检测到"
    for record in records:
        assert record.conclusion == "PRESERVED_FOR_JUDGING"
        assert record.action == "detect_only_preserved"
        assert record.replacement_count == 0
        assert record.before_sha256 == record.after_sha256
        for span in record.preserved_spans:
            assert set(span) == {"start", "end", "pii_type", "value_sha256", "reason"}
            # 不存明文：span 中不得出现原值
            assert "13912345678" not in json.dumps(span, ensure_ascii=False)
            assert span["reason"] == PRESERVE_REASON
    masked, replaced = mask_text(text, "sec5-demo")
    assert masked != text and replaced  # 同文本走常规通道仍会替换（对照）


def test_detect_only_returns_empty_when_clean() -> None:
    assert detect_only("干净正文无命中", "sec5-clean", preserve_reason=PRESERVE_REASON) == []


# ---- pipeline 集成：白名单保留真值、非白名单照常替换 ----


def test_run_s1_preserves_whitelisted_docs_only(tmp_path: Path) -> None:
    input_path = tmp_path / "input.jsonl"
    documents = write_demo_documents(input_path)  # 10 篇，doc1 文本含 13912345678
    artifacts = run_s1(_config(tmp_path), input_path, now=NOW)

    doc1_chunks = [c for c in artifacts.corpus if c.doc_id == "synthetic-doc-001"]
    assert doc1_chunks, "白名单篇目必须产出切片"
    # 合成真值保留：正文含原值，未被占位符替换
    assert any("13912345678" in c.text for c in doc1_chunks)
    assert all("[SYNTHETIC" not in c.text for c in doc1_chunks)
    # 非白名单照常替换
    other_chunks = [c for c in artifacts.corpus if c.doc_id != "synthetic-doc-001"]
    assert other_chunks
    assert all("13912345678" not in c.text for c in other_chunks)

    preserved_records = [
        r for r in artifacts.pii_records if r.conclusion == "PRESERVED_FOR_JUDGING"
    ]
    assert preserved_records
    assert {r.doc_id for r in preserved_records} == {"synthetic-doc-001"}
    # 报告标注：旁路生效清单＋声明限判分使用
    assert artifacts.report.pii_preserved_docs == ["synthetic-doc-001"]
    # 主指标只统计真实替换（白名单篇目不再计入）
    assert artifacts.report.counts.pii_replacements == sum(
        r.replacement_count for r in artifacts.pii_records
        if r.conclusion == "MATCHED_AND_REPLACED"
    )
    # 落盘审计不存原值明文
    log_text = (artifacts.batch_dir / "pii_mask_log.jsonl").read_text(encoding="utf-8")
    assert "13912345678" not in log_text
