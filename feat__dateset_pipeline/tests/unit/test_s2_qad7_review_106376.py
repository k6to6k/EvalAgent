# -*- coding: utf-8 -*-
"""106376 单测：蔡俊杰 D7 复核意见②③补验证（零模型调用）。

②正常 runner 入口（run_qad7_offline）重放语义：
  - 反例 1（改摘要为全 0）：既有件 content_digest 被篡改为全 0 → 复用前
    重算摘要+核验报告可检出，计入失败汇总，文件不被覆盖；
  - 反例 2（改题面）：重放时源题面漂移 → ①漂移 issue + 内容字段冲突
    （question），计入失败汇总，仍复用不新增；
  - 反例 3（换改写）：manual_paraphrases 变化 → 内容字段冲突
    （paraphrases）明确报出，计入失败汇总；
  - 正例：干净重放零 issue、不进失败汇总、文件不动。
③类型/值域：mix 字符串权重与 2.5 跳（含字符串『2』）拒绝。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.qad7 import (
    D7DerivationError,
    D7SourceCase,
    derive_d7_case,
    run_qad7_offline,
    validate_d7_case,
)

VERSIONS = {"QA-D1": "82题集@98699链（0001=r2 ACCEPT_R2_OFFLINE）"}
MANUAL = {"QAD1-0001": ["人工改写一", "人工改写二"]}


def _src(question: str = "某保险产品涵盖哪三种先进疗法？") -> D7SourceCase:
    return D7SourceCase(
        case_id="QAD1-0001", dataset_id="QA-D1", revision="r2",
        question=question,
        gold_doc_ids=["insurance-98408a17e7eb1dd597a9f988"],
        answer_points=["质子重离子", "硼中子俘获", "光免疫疗法"],
        gold_spans=["覆盖以下三种先进疗法："],
        paraphrases=None, source_enum="synthetic",
        source_fact="106376 回归源（不入登记）",
        relevance_grades_source={"insurance-98408a17e7eb1dd597a9f988": 3},
        source_path="tests/unit/test_s2_qad7_review_106376.py",
        content_sha256="e15800ba" + "0" * 56)


def _run(root: Path, sources, manual=None):
    return run_qad7_offline(sources, root, source_dataset_versions=VERSIONS,
                            manual_paraphrases=manual,
                            fixed_dataset_versions=VERSIONS)


def _stored(root: Path):
    return json.loads((root / "QAD7-0001" / "d7_candidate.json").read_text(encoding="utf-8"))


def _write_stored(root: Path, rec: dict) -> None:
    (root / "QAD7-0001" / "d7_candidate.json").write_text(
        json.dumps(rec, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")


def test_positive_clean_replay_still_passes(tmp_path: Path):
    _run(tmp_path, [_src()], manual=MANUAL)
    s2 = _run(tmp_path, [_src()], manual=MANUAL)
    pc = s2["per_case"][0]
    assert s2["identity_reused"] == 1 and s2["derived"] == 0
    assert pc["replay_drift_issues"] == []
    assert s2.get("replay_drift_fail", 0) == 0
    assert s2["replay_checked"] == 1
    assert s2["validation_fail"] == 0 and s2["validation_pass"] == 0  # 本段零派生


def test_replay_digest_tampered_all_zero_flagged(tmp_path: Path):
    """反例 1：改摘要为全 0——复用前重算并核验报告可检出。"""
    _run(tmp_path, [_src()], manual=MANUAL)
    rec = _stored(tmp_path)
    rec["content_digest"] = "0" * 64            # 篡改登记摘要
    _write_stored(tmp_path, rec)
    before = (tmp_path / "QAD7-0001" / "d7_candidate.json").read_bytes()
    s2 = _run(tmp_path, [_src()], manual=MANUAL)
    pc = s2["per_case"][0]
    assert any("内容摘要自不一致" in i for i in pc["replay_drift_issues"])
    assert s2["replay_drift_fail"] == 1 and s2["validation_fail"] == 1
    assert (tmp_path / "QAD7-0001" / "d7_candidate.json").read_bytes() == before
    assert not (tmp_path / "QAD7-0002").exists()   # 复用不新增


def test_replay_report_digest_mismatch_flagged(tmp_path: Path):
    """报告摘要与终态不一致——复用核验报告可检出。"""
    _run(tmp_path, [_src()], manual=MANUAL)
    rp = tmp_path / "QAD7-0001" / "validation_report.json"
    rep = json.loads(rp.read_text(encoding="utf-8"))
    rep["content_digest"] = "f" * 64
    rp.write_text(json.dumps(rep, ensure_ascii=False, indent=1) + "\n",
                  encoding="utf-8", newline="\n")
    s2 = _run(tmp_path, [_src()], manual=MANUAL)
    assert any("validation_report 摘要与终态复算不一致" in i
               for i in s2["per_case"][0]["replay_drift_issues"])
    assert s2["validation_fail"] == 1


def test_replay_question_drift_into_failure_summary(tmp_path: Path):
    """反例 2：改题面——①漂移 + 内容字段冲突（question）计入失败汇总。"""
    _run(tmp_path, [_src()], manual=MANUAL)
    s2 = _run(tmp_path, [_src(question="题面已漂移：还涵盖哪些疗法？")], manual=MANUAL)
    pc = s2["per_case"][0]
    assert any("题面" in i for i in pc["replay_drift_issues"])
    assert any("复用冲突" in i and "question" in i for i in pc["replay_drift_issues"])
    assert s2["identity_reused"] == 1 and s2["derived"] == 0
    assert s2["replay_drift_fail"] == 1 and s2["validation_fail"] == 1
    assert "题面已漂移" not in _stored(tmp_path)["question"]   # 复用不覆盖


def test_replay_manual_paraphrase_change_reports_conflict(tmp_path: Path):
    """反例 3：换改写——manual_paraphrases 变化明确报冲突。"""
    _run(tmp_path, [_src()], manual=MANUAL)
    s2 = _run(tmp_path, [_src()], manual={"QAD1-0001": ["另一套改写甲"]})
    pc = s2["per_case"][0]
    assert any("复用冲突" in i and "paraphrases" in i for i in pc["replay_drift_issues"])
    assert s2["replay_drift_fail"] == 1 and s2["validation_fail"] == 1
    assert _stored(tmp_path)["paraphrases"] == MANUAL["QAD1-0001"]  # 不覆盖


def test_mix_string_weight_rejected_not_crash():
    """③mix 字符串权重——类型检查报 issue，不崩溃。"""
    src = _src()
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS,
                         manual_paraphrases=MANUAL["QAD1-0001"])
    rec["source_dataset_mix"] = {"QA-D1": "1.0"}
    issues = validate_d7_case(rec, {src.case_id: src}, fixed_dataset_versions=VERSIONS)
    assert any("非数值权重" in i and "QA-D1" in i for i in issues)
    rec2 = derive_d7_case(src, source_dataset_versions=VERSIONS,
                          manual_paraphrases=MANUAL["QAD1-0001"])
    rec2["source_dataset_mix"] = "QA-D1:1.0"
    issues2 = validate_d7_case(rec2, {src.case_id: src}, fixed_dataset_versions=VERSIONS)
    assert any("source_dataset_mix 须为对象" in i for i in issues2)


def test_hop_count_2_5_and_string_rejected():
    """③2.5 跳/字符串『2』——源模型前置类型拒绝；记录侧值域检查报 issue。"""
    with pytest.raises(Exception) as e1:
        D7SourceCase(case_id="QAD3-0099", dataset_id="QA-D3", revision="r2",
                     question="q", gold_doc_ids=["d1", "d2"], hop_count=2.5)
    assert "2.5" in str(e1.value)
    with pytest.raises(Exception) as e2:
        D7SourceCase(case_id="QAD3-0099", dataset_id="QA-D3", revision="r2",
                     question="q", gold_doc_ids=["d1", "d2"], hop_count="2")
    assert "hop_count 须为整数" in str(e2.value)
    # 记录侧：D3 派生件 hop_count=2.5 → ⑨ 类型 issue
    d3 = D7SourceCase(case_id="QAD3-0099", dataset_id="QA-D3", revision="r2",
                      question="q", gold_doc_ids=["d1", "d2"], hop_count=2)
    rec = derive_d7_case(d3, source_dataset_versions={"QA-D3": "v"})
    rec["hop_count"] = 2.5
    issues = validate_d7_case(rec, {d3.case_id: d3})
    assert any("hop_count 须为整数" in i and "2.5" in i for i in issues)
