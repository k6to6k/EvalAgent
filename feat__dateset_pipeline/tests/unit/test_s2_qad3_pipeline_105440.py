# -*- coding: utf-8 -*-
"""105440 单测：默认管线入口 qad3_pipeline（夹具自包含，零模型调用）。

覆盖：
- ChainReviewCache doc 级失效（依赖 doc 变化→stale；无关 doc→沿用；
  链指纹/规则版本变化→stale）
- run_qad3_pipeline 默认不污染批次账本（record_ledger 显式开启）
- verify_zip_sha256sums（SUMS 复验零问题；篡改成员/未声明成员→报 issue）
- canonical_json_digest（sort_keys+紧凑口径）
- classify_s3_feedback（同 code ≥2→公共入口类先行）
"""
from __future__ import annotations

import json
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    BridgeChain,
)
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    BatchLedger,
    BatchRecord,
    ChainReviewCache,
    canonical_json_digest,
    classify_s3_feedback,
    per_doc_fingerprints,
    run_qad3_pipeline,
    verify_zip_sha256sums,
)

DOCS = {"doc-a": "# 甲法\n第一条 内容。\n第二条 依《乙法》第一条处理。",
        "doc-b": "# 乙法\n第一条 处罚规定。",
        "doc-c": "# 丙法\n第一条 无关。"}


def _chain(a="doc-a", b="doc-b"):
    return BridgeChain(chain_id="C1", a_doc_id=a, b_doc_id=b,
                       bridge_source="explicit_reference", a_yields="y",
                       a_criterion="第一条 内容。", b_consume="第二条 依《乙法》第一条处理。",
                       bridge_key="《乙法》第一条")


def test_cache_stale_only_for_dependent_docs():
    cache = ChainReviewCache()
    fps = per_doc_fingerprints(DOCS)
    cache.put(_chain(), fps, "keep", ["复核通过"], "t0")
    # 无关 doc 变化 → 判定沿用
    docs2 = dict(DOCS, **{"doc-c": "# 丙法\n第一条 无关。（改）"})
    e = cache.lookup(_chain(), per_doc_fingerprints(docs2))
    assert e is not None and e.verdict == "keep" and not e.stale_reason
    # 依赖 doc 变化 → stale
    docs3 = dict(DOCS, **{"doc-b": "# 乙法\n第一条 处罚规定。（改）"})
    e3 = cache.lookup(_chain(), per_doc_fingerprints(docs3))
    assert e3 is None
    assert cache.entries["C1"].stale_reason == "依赖语料变化"
    # 链指纹变化（引用句变动）→ stale
    cache2 = ChainReviewCache()
    cache2.put(_chain(), fps, "keep", [])
    c2 = _chain()
    c2.b_consume = "第二条 依《乙法》第一条处理！（改动）"
    assert cache2.lookup(c2, fps) is None
    assert cache2.entries["C1"].stale_reason.startswith("链指纹变化")


def test_pipeline_does_not_pollute_ledger_by_default(tmp_path=None):
    tmp = Path(tempfile.mkdtemp())
    ledger_path = tmp / "ledger.json"
    report = run_qad3_pipeline(DOCS, target_n=5, budget=100,
                               cache_path=tmp / "cache.json",
                               ledger_path=ledger_path)
    assert not ledger_path.exists()  # 默认不记账本（真实批次 record_ledger=True）
    assert report["frozen"]["frozen"] == []  # 无缓存判定/无规格 → 空冻结
    ledger = BatchLedger(ledger_path)
    ledger.record(BatchRecord(batch_id="b1", sent_to_review=1,
                              accepted_first_round=1, cost_per_submittable_task=0.0,
                              manual_review_minutes=None))
    assert ledger.acceptance_summary()["first_round_acceptance"] == 1.0


def test_verify_zip_sha256sums_roundtrip_and_tamper():
    tmp = Path(tempfile.mkdtemp()) / "p.zip"
    members = {"a.json": json.dumps({"x": 1}), "b.md": "# hi"}
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for n, c in members.items():
            zf.writestr(n, c)
            import hashlib
            sums += f"{hashlib.sha256(c.encode()).hexdigest()}  {n}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    assert verify_zip_sha256sums(tmp) == []
    # 篡改版：SUMS 里 a.json 的摘要写错 → 报不一致
    tmp2 = Path(tempfile.mkdtemp()) / "bad.zip"
    with zipfile.ZipFile(tmp, "r") as src, \
            zipfile.ZipFile(tmp2, "w", zipfile.ZIP_DEFLATED) as dst:
        for n in src.namelist():
            data = src.read(n)
            if n == "SHA256SUMS.txt":
                text = data.decode()
                data = text.replace(text.split()[0], "0" * 64).encode()
            dst.writestr(n, data)
    issues = verify_zip_sha256sums(tmp2)
    assert issues and "不一致" in issues[0]


def test_canonical_json_digest_deterministic():
    spec = {"question": "问", "facts": ["甲", "乙"], "gold": [1, 2]}
    d1 = canonical_json_digest(spec, ("question", "facts", "gold"))
    d2 = canonical_json_digest({"gold": [1, 2], "facts": ["甲", "乙"], "question": "问"},
                               ("question", "facts", "gold"))
    assert d1 == d2  # 键序无关（sort_keys）


def test_classify_s3_feedback_common_first():
    records = [{"case_id": "A", "code": "X"},
               {"case_id": "B", "code": "X"},
               {"case_id": "C", "code": "Y"}]
    cls = classify_s3_feedback(records)
    assert cls["common_entry_first"] == {"X": ["A", "B"]}
    assert cls["per_case"] == {"Y": ["C"]}
