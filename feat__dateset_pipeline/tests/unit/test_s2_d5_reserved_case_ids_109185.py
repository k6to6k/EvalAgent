# -*- coding: utf-8 -*-
"""109185：run_d5_gen 预留号段（reserved_case_ids）单元回归（零模型调用）。

用替身 provider 验证：预留号并入占用集不由本批分配；与在用号冲突即抛错。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.qad5_gen import (
    D5GenTaskSpec, run_d5_gen)


def _spec(tid: str) -> D5GenTaskSpec:
    return D5GenTaskSpec(
        task_id=tid, doc_id="doc-r",
        question_intent="汇总问答任务——主体：《测试文件》。题面所问维度（1 项）：「金额」；共登记 1 条逐字要点",
        context_chunks=[{"chunk_id": "doc-r#c1", "text": "该办法规定处罚金额为三万元。"}],
        reference_facts=[{"group": "该办法", "facet": "金额", "fact": "该办法规定处罚金额为三万元。",
                          "evidence_span": "该办法规定处罚金额为三万元。"}],
        batch_id="TEST109185", run_id=f"run-{tid}")


class _FakeProvider:
    max_retries = 0
    last_call_report = {"model_configured": "GLM-5.3", "model_reported": "glm-5.3",
                        "usage": {"total_tokens": 123}}

    def complete(self, prompt, *, model, temperature, seed, **kw):
        return json.dumps({
            "status": "generated",
            "question": "该办法规定处罚金额是多少？",
            "paraphrases": ["处罚金额为何？", "金额多少？"],
            "gold_answer": "三万元",
            "key_facts": [{"fact": "处罚金额三万元",
                           "evidence_span": "该办法规定处罚金额为三万元。"}],
        })


def test_reserved_ids_skip_numbering(tmp_path: Path):
    scan_root = tmp_path / "hist"
    scan_root.mkdir()
    (scan_root / "candidates.jsonl").write_text(
        json.dumps({"case": {"case_id": "QAD5-0001", "dataset_id": "QA-D5",
                             "question": "q", "paraphrases": [], "gold_answer": "a",
                             "key_facts": [], "required_citations": [], "source": "s",
                             "metadata": {}}}) + "\n", encoding="utf-8")
    out = tmp_path / "run"
    run_d5_gen([_spec("T1")], provider=_FakeProvider(), model="GLM-5.3",
               output_root=out, data_root=scan_root, chars_per_token=2.2,
               pre_call_cap=10_000, est_verify=False, id_scan_root=scan_root,
               reserved_case_ids=["QAD5-0002", "QAD5-0003"])
    cand = next(out.glob("*/candidates.jsonl"))
    line = next(x for x in cand.read_text(encoding="utf-8").splitlines() if x.strip())
    cid = json.loads(line)["case"]["case_id"]
    assert cid == "QAD5-0004", f"应跳过预留号段从 0004 起，实际 {cid}"


def test_reserved_id_conflict_rejected(tmp_path: Path):
    scan_root = tmp_path / "hist2"
    scan_root.mkdir()
    (scan_root / "candidates.jsonl").write_text(
        json.dumps({"case": {"case_id": "QAD5-0007", "dataset_id": "QA-D5",
                             "question": "q", "paraphrases": [], "gold_answer": "a",
                             "key_facts": [], "required_citations": [], "source": "s",
                             "metadata": {}}}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="冲突"):
        run_d5_gen([_spec("T1")], provider=_FakeProvider(), model="GLM-5.3",
                   output_root=tmp_path / "run2", data_root=scan_root,
                   chars_per_token=2.2, pre_call_cap=10_000, est_verify=False,
                   id_scan_root=scan_root,
                   reserved_case_ids=["QAD5-0007"])


def test_reserved_id_bad_prefix_rejected(tmp_path: Path):
    scan_root = tmp_path / "hist3"
    scan_root.mkdir()
    with pytest.raises(ValueError, match="QAD5-xxxx"):
        run_d5_gen([_spec("T1")], provider=_FakeProvider(), model="GLM-5.3",
                   output_root=tmp_path / "run3", data_root=scan_root,
                   chars_per_token=2.2, pre_call_cap=10_000, est_verify=False,
                   id_scan_root=scan_root,
                   reserved_case_ids=["QAD3-0100"])
