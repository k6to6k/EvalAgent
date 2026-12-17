"""QA-D3 自编桥接语料回归（需求 88863）：零模型调用。

覆盖：S1BatchReader 现有读取流程（QA-D3 视角）、跨文档 seed、3 例结构校验、
答案不泄露（单文档 + 题面）、synthetic/测试用途/编写来源标注、关联唯一、
S1 批次未修改（B-11-02 语料指纹不变）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader
from openkb_eval.datasets.builder.s2_generate.qad3 import (
    MultiHopCase,
    validate_multihop,
)

REPO = Path(__file__).resolve().parents[2]
BR = REPO / "data/s2_integration/qad3_bridge_selfauthored_20261110"


def _corpus_texts() -> dict[str, str]:
    texts: dict[str, list[str]] = {}
    for line in (BR / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
        c = json.loads(line)
        texts.setdefault(c["doc_id"], []).append(c["text"])
    return {k: "\n".join(v) for k, v in texts.items()}


# ① 现有读取流程：S1BatchReader 以 QA-D3 视角读取自编语料，3 种子全通过
def test_reader_flow_passes() -> None:
    if not (BR / "corpus.jsonl").exists():
        pytest.skip("自编桥接语料尚未生成")
    out = S1BatchReader(batch_dir=BR, dataset_id="QA-D3", max_seeds=10, batch_id=BR.name).check()
    s = out.summary
    assert (s.applicable, s.valid, s.error, s.skipped) == (3, 3, 0, 0)


# ② 跨文档 seed：每 seed 引用两份不同文档的 chunk（顺序保留）
def test_cross_doc_seeds() -> None:
    seeds = [
        json.loads(x)
        for x in (BR / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    docs = {
        json.loads(x)["chunk_id"]: json.loads(x)["doc_id"]
        for x in (BR / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
    }
    assert len(seeds) == 3
    for s in seeds:
        doc_ids = [docs[c] for c in s["chunk_ids"]]
        assert len(doc_ids) == 2 and doc_ids[0] != doc_ids[1]  # 跨文档
        assert s["scenario"] == "multi_hop" and s["target_datasets"] == ["QA-D3"]


# ③ 3 例结构校验通过；题面/单文档不泄露完整答案；关联唯一（映射键只出现一次）
def test_three_cases_valid_and_no_leak() -> None:
    recs = [
        json.loads(x)
        for x in (BR / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    texts = _corpus_texts()
    assert len(recs) == 3
    for rec in recs:
        case = MultiHopCase.model_validate(rec["case"])
        assert validate_multihop(case, texts) == []
        # 完整答案句不在任何单文档、不在题面
        for doc_text in texts.values():
            assert case.final_answer not in doc_text
        assert case.final_answer not in case.question
        # hop1 桥接键在 docA 中唯一（每员工/设备/项目仅一行映射）
        hop1_doc = texts[case.hops[0].hop_doc_id]
        key_entity = {"QAD3-0004": "张伟", "QAD3-0005": "SRV-01", "QAD3-0006": "PRJ-2026-Alpha"}[
            case.case_id
        ]
        assert hop1_doc.count(key_entity) == 1


# ④ synthetic/测试用途/编写来源标注（逐 chunk provenance + author_note）
def test_synthetic_annotations() -> None:
    for line in (BR / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
        c = json.loads(line)
        assert c["provenance"]["classification"] == "synthetic"
        assert c["provenance"]["authorization_ref"].startswith("SYNTHETIC-D3-BRIDGE-TEST")
        assert "S2 自编" in c["author_note"] and "测试" in c["author_note"]
    s = json.loads((BR / "summary.json").read_text(encoding="utf-8"))
    assert s["is_test_output"] is True and s["model_calls"] == 0
    for line in (BR / "candidates.jsonl").read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        assert r["case"]["metadata"]["is_test_output"] is True
        assert r["trace"]["model_calls"] == 0


# ⑤ S1 批次未修改：B-11-02 input_snapshot 语料指纹与登记一致
def test_s1_batches_untouched() -> None:
    s1_corpus = REPO / "data/s2_integration/B-2026-11-02/input_snapshot/corpus.jsonl"
    h = hashlib.sha256(s1_corpus.read_bytes()).hexdigest()
    assert h == "8bcb30450f05b4d2cd744bd868be3d0bdd857c470cb0317174395a1a7d829f16"
    # 自编语料独立目录，authorization_ref 与 S1 语料不同源
    for line in (BR / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
        assert json.loads(line)["provenance"]["authorization_ref"] != "SYNTHETIC-SEMANTIC-DEMO"
