"""QA-D5 回答输入离线适配回归（需求 92541-②）：零模型调用；夹具明确标注。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.qad5_answers import (
    PROBE_CONTRACT,
    build_diagnostic_inputs,
    run_qad5_answer_ingest,
    validate_records,
)

REPO = Path(__file__).resolve().parents[2]
D5_RUN = REPO / "data/s2_integration/qad5_offline_run_20261115"


def _candidates() -> list[dict]:
    return [
        json.loads(x)
        for x in (D5_RUN / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]


def _rec(cid: str, **kw) -> dict:
    r = {
        "case_id": cid,
        "question_used": "q",
        "answer": "示例回答",
        "citations": [{"doc_id": "semantic-fin-expense", "span": "…", "score": 0.9}],
        "latency_ms": 120,
        "tokens_in": 10,
        "tokens_out": 20,
        "refusal": False,
        "refusal_reason": None,
        "error_code": None,
        "captured_at": "2026-11-17T00:00:00Z",
        "capture_source": "test-fixture",
        "is_test_fixture": True,
        "run_id": "r1",
    }
    r.update(kw)
    return r


# ① 契约明确：协议 §3.1 QueryResult 字段与语义在册（复用而非发明）
def test_probe_contract_registered() -> None:
    assert PROBE_CONTRACT["spec"].startswith("OpenKB-Eval 适配器协议规范 §3.1")
    for f in ("answer", "citations", "refusal", "refusal_reason", "trace_info"):
        assert f in PROBE_CONTRACT["fields"]
    assert any("拒答是正常结果" in s for s in PROBE_CONTRACT["semantics"])


# ② 记录契约校验：缺必填/夹具未显式标注 → 拒绝（防伪装真实）
def test_validate_records_rejects_unmarked_fixture() -> None:
    bad = _rec("QAD5-0001")
    del bad["is_test_fixture"]
    assert any("is_test_fixture" in i for i in validate_records([bad]))
    assert validate_records([_rec("QAD5-0001")]) == []


# ③ 诊断输入字段保全：题号/双 run_id/answer/上下文/文档标识/调用状态
def test_diagnostic_input_fields_preserved(tmp_path) -> None:
    cands = _candidates()
    recs = [
        _rec("QAD5-0001"),
        _rec("QAD5-0002", refusal=True, refusal_reason="insufficient_context"),
        _rec("QAD5-0003", citations=[], trace_info=None),
    ]
    outs = build_diagnostic_inputs(records=recs, candidates=cands, fixture_run_id="f1")
    by = {o["case_id"]: o for o in outs}
    o1 = by["QAD5-0001"]
    assert (
        o1["answer_actual"] == "示例回答" and o1["candidate_run_id"] and o1["answer_run_id"] == "r1"
    )
    assert o1["retrieval_context"]["cited_doc_ids"] == ["semantic-fin-expense"]
    assert o1["faithfulness_applicable"] is True
    # 拒答是正常调用：状态保留、不计为错误
    o2 = by["QAD5-0002"]
    assert o2["call_status"]["refusal"] is True and o2["call_status"]["error_code"] is None
    # refusal=false 且无 citations：协议『无引用』降级 + faithfulness N/A（不伪造上下文）
    o3 = by["QAD5-0003"]
    assert o3["faithfulness_applicable"] is False
    assert "无引用" in o3["retrieval_context"]["no_citation_note"]
    assert "N/A" in o3["faithfulness_note"] or "不伪造" in o3["faithfulness_note"]
    assert all(o["is_test_fixture"] for o in outs)  # 夹具标注显式


# ④ 探针错误（1001 超时）→ answer 不可用、faithfulness 不适用
def test_probe_error_marks_answer_unusable() -> None:
    recs = [_rec("QAD5-0001", error_code=1001, answer=None)]
    outs = build_diagnostic_inputs(records=recs, candidates=_candidates(), fixture_run_id="f1")
    o = outs[0]
    assert o["faithfulness_applicable"] is False and "error_code" in o["faithfulness_note"]


# ⑤ 题号未对齐候选 → 拒绝（防错位诊断输入）
def test_case_id_must_align_candidates() -> None:
    with pytest.raises(ValueError, match="不存在"):
        build_diagnostic_inputs(
            records=[_rec("QAD5-9999")], candidates=_candidates(), fixture_run_id="f1"
        )


# ⑥ 完整入口（CLI 等价函数）：夹具记录跑通 + 指纹 + 夹具汇总
def test_ingest_entry_with_fixtures(tmp_path) -> None:
    recs_p = tmp_path / "records.jsonl"
    recs_p.write_text(
        "".join(json.dumps(_rec(f"QAD5-000{i}"), ensure_ascii=False) + "\n" for i in (1, 2, 3)),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    s = run_qad5_answer_ingest(
        records_path=recs_p, candidates_path=D5_RUN / "candidates.jsonl", out_dir=out
    )
    assert s["counts"] == {
        "records": 3,
        "diagnostic_inputs": 3,
        "fixtures": 3,
        "faithfulness_applicable": 3,
        "refusals": 0,
        "probe_errors": 0,
    }
    assert s["all_test_fixtures"] is True and s["model_calls"] == 0
    import hashlib

    blob = (out / "diagnostic_inputs.jsonl").read_text(encoding="utf-8")
    assert (
        s["delivery_digests"]["diagnostic_inputs.jsonl"]
        == hashlib.sha256(blob.encode()).hexdigest()
    )
    # 非空目录拒绝
    with pytest.raises(ValueError, match="非空"):
        run_qad5_answer_ingest(
            records_path=recs_p, candidates_path=D5_RUN / "candidates.jsonl", out_dir=out
        )
    # 输出中不出现『真实系统回答』冒称：disclaimer 与逐条 pipeline_note 在册
    assert "非真实系统回答" in s["disclaimer"]
    assert all("非真实系统回答" in json.loads(x)["pipeline_note"] for x in blob.splitlines())
