"""103909：build_s3_intake 集成送审前逐项核对——BLOCK 计入 blocking_findings。

最小 run_dir 夹具（generation_summary/candidates/verification_facts/provider_calls）
+ 受控 batch_dir（corpus/s1_report）；验证 presubmit_review 字段与明细落盘。
"""
from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.s3_intake import build_s3_intake


def _make_batch(tmp: Path) -> Path:
    batch = tmp / "batch"
    batch.mkdir()
    (batch / "corpus.jsonl").write_text(
        json.dumps({"chunk_id": "c1", "doc_id": "d1", "text": "等待期30天",
                    "text_sha256": "x", "content_sha256": "y",
                    "token_start": 0, "token_end": 5}, ensure_ascii=False) + "\n",
        encoding="utf-8")
    (batch / "s1_report.json").write_text(
        json.dumps({"batch_id": "B-TEST", "counts": {"input_documents": 1}}, ensure_ascii=False),
        encoding="utf-8")
    return batch


def _make_run(tmp: Path, *, question: str, facts: list[str], spans: list[str]) -> Path:
    run = tmp / "run"
    run.mkdir(exist_ok=True)
    (run / "generation_summary.json").write_text(
        json.dumps({"batch_id": "B-TEST", "run_id": "run-T001", "is_test_output": True,
                    "counts": {"seeds_attempted": 1}}, ensure_ascii=False),
        encoding="utf-8")
    case = {
        "case_id": "QAD1-0001", "dataset_id": "QA-D1", "question": question,
        "paraphrases": [], "gold_doc_ids": ["d1"],
        "gold_spans": [{"doc_id": "d1", "span": s} for s in spans],
        "relevance_grades": [{"doc_id": "d1", "grade": 2}], "ranking_annotations": None,
        "scenario": "same_domain", "difficulty": "easy", "source": "synthetic",
        "evaluation_k": 5,
    }
    trace = {"case_id": "QAD1-0001", "run_id": "run-T001", "batch_id": "B-TEST",
             "unit_revision": "r1"}
    (run / "candidates.jsonl").write_text(
        json.dumps({"case": case, "trace": trace}, ensure_ascii=False) + "\n", encoding="utf-8")
    (run / "verification_facts.json").write_text(
        json.dumps({"QAD1-0001": facts}, ensure_ascii=False), encoding="utf-8")
    (run / "provider_calls.jsonl").write_text("", encoding="utf-8")
    (run / "generation_failures.jsonl").write_text("", encoding="utf-8")
    return run


def test_intake_blocks_on_presubmit_finding(tmp_path) -> None:
    batch = _make_batch(tmp_path)
    run = _make_run(
        tmp_path,
        question="该保险的档位如何设置？各档位保额是多少？",
        facts=["档位设置低档50000元、中档100000元"],
        spans=["| 低档 50,000元 | 中档 100,000元 | 高档 200,000元 |"],
    )
    manifest = build_s3_intake(run, batch_dir=batch, expect_batch="B-TEST")
    assert manifest["presubmit_review"]["reviewed"] == 1
    assert manifest["presubmit_review"]["blocked"] == 1
    assert any(
        c.startswith("PRESUBMIT_QAD1-0001:QUESTION_CONTEXT_MISSING_PRODUCT")
        for c in manifest["blocking_findings"]
    )
    detail = [
        json.loads(line)
        for line in (run / "s3_intake" / "presubmit_review.jsonl").read_text(
            encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert detail and detail[0]["disposition"] == "BLOCK"
    assert detail[0]["findings"][0]["code"] == "QUESTION_CONTEXT_MISSING_PRODUCT"


def test_intake_passes_with_named_product(tmp_path) -> None:
    batch = _make_batch(tmp_path)
    run = _make_run(
        tmp_path,
        question="全民星·中端医疗（2026互联网升级版）的档位如何设置？各档位保额是多少？",
        facts=["档位设置低档50000元、中档100000元"],
        spans=["| 低档 50,000元 | 中档 100,000元 | 高档 200,000元 |"],
    )
    manifest = build_s3_intake(run, batch_dir=batch, expect_batch="B-TEST")
    assert manifest["presubmit_review"]["blocked"] == 0
    assert not any("PRESUBMIT_" in c for c in manifest["blocking_findings"])
