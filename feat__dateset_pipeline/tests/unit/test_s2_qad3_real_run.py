"""QA-D3 首轮真实运行产物回归（需求 91333）：只读核验，零模型调用。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
RUN = REPO / "data/s2_integration/qad3_real_run_20261114"


# ① 请求口径：3/3 用满、重试 0、无补发；逐次留痕 3 条
def test_request_accounting() -> None:
    if not (RUN / "summary.json").exists():
        pytest.skip("真实运行产物尚未生成")
    s = json.loads((RUN / "summary.json").read_text(encoding="utf-8"))
    assert s["http_requests_used"] == 3 and s["request_cap"] == 3
    assert s["sdk_retries"] == 0
    assert len(s["outcomes"]) == 3
    calls = [
        json.loads(x)
        for x in (RUN / "provider_calls_sanitized.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    assert len(calls) == 3 and all(c["sdk_retries"] == 0 for c in calls)
    assert all("api_key" not in json.dumps(c) for c in calls)  # 脱敏


# ② 成功 1 题：结构完整、证据逐字、不泄露、模型生成来源在案
def test_accepted_case_integrity() -> None:
    if not (RUN / "candidates.jsonl").exists():
        pytest.skip("真实运行产物尚未生成")
    recs = [
        json.loads(x)
        for x in (RUN / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    assert len(recs) == 1
    rec = recs[0]
    case, trace = rec["case"], rec["trace"]
    assert case["case_id"] == "QAD3-0008"
    assert trace["run_id"].startswith("run-") and trace["model_calls"] == 1
    assert trace["case_origin"]["kind"] == "model_generated_candidate"
    assert trace["case_origin"]["real_generation_executed"] is True
    assert trace["is_test_output"] is True and trace["semantic_check"] == "left_to_S3"
    # 证据逐字在文档（corpus 来自自编语料）
    corpus = {}
    bridge_lines = (
        (REPO / "data/s2_integration/qad3_bridge_selfauthored_20261110/corpus.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    for x in bridge_lines:
        if x.strip():
            c = json.loads(x)
            corpus[c["doc_id"]] = c["text"]
    for h in case["hops"]:
        assert h["evidence_span"] in corpus[h["hop_doc_id"]]
    # 不泄露：完整答案句不在任何单文档或题面
    for text in corpus.values():
        assert case["final_answer"] not in text
    assert case["final_answer"] not in case["question"]


# ③ 失败 2 次：parse_failed 留痕、编号消耗、无静默丢弃
def test_failures_recorded() -> None:
    if not (RUN / "summary.json").exists():
        pytest.skip("真实运行产物尚未生成")
    s = json.loads((RUN / "summary.json").read_text(encoding="utf-8"))
    by_outcome = [o["outcome"] for o in s["outcomes"]]
    assert by_outcome.count("parse_failed") == 2 and by_outcome.count("accepted") == 1
    for o in s["outcomes"]:
        assert o.get("elapsed_s", 0) > 0
        if o["outcome"] != "accepted":
            assert o.get("detail")  # 失败必须带 detail 留痕
    # 编号消耗：0007/0009 出现在 outcomes（虽未成功落盘，编号已分配）
    ids = {o["case_id"] for o in s["outcomes"]}
    assert {"QAD3-0007", "QAD3-0008", "QAD3-0009"} == ids


# ④ 不覆盖人工参考包与预审包（原样保留）
def test_reference_packages_untouched() -> None:
    ref = REPO / "data/s2_integration/qad3_bridge_selfauthored_20261110/candidates.jsonl"
    pre = REPO / "data/s3_handover/QA-D3_bridge_round1_20261114/candidates.jsonl"
    assert ref.exists() and pre.exists()
    ref_recs = [json.loads(x) for x in (ref).read_text(encoding="utf-8").splitlines() if x.strip()]
    assert [r["case"]["case_id"] for r in ref_recs] == ["QAD3-0004", "QAD3-0005", "QAD3-0006"]
    for r in ref_recs:
        assert r["trace"]["author"] == "human_offline(S2)"  # 人工包未被改写
