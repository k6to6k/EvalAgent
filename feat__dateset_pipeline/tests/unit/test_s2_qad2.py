"""QA-D2 最小闭环回归（需求 88181）：零真实模型调用（替身离线）。

覆盖：原题直通零模型／来源标记不套 BEIR_NATIVE／域外待核／表格整体保留／
算术答案无字面 span 不伪造／paraphrases 不臆造／编号与 QAD1 隔离只递增／
自出题管线（预算+指纹+跨运行+批内精确查重+span 字面校验）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig
from openkb_eval.datasets.builder.s2_generate.models import (
    QAD2_NATIVE_SOURCE_MARK,
    CaseIdAllocator,
)
from openkb_eval.datasets.builder.s2_generate.qad2 import (
    ExternalStatus,
    build_qad2_prompt,
    convert_native_entry,
    infer_difficulty,
    new_qad2_allocator,
    selfgen_one,
)

NOW = datetime(2026, 11, 9, tzinfo=timezone.utc)

TABLE_TEXT = (
    "| | 2020 | 2019 |\n| --- | --- | --- |\n| Revenue | $ 1000 | $ 900 |\n"
    "| Net Income | $ 100 | $ 90 |\n"
    "The table presents amounts in millions of U.S. dollars."
)


def _entry(questions: list[dict]) -> dict:
    return {
        "seed_id": "SEED-000001",
        "native_id": "native-abc-001",
        "official_entry": {
            "table": {"uid": "native-abc-001"},
            "paragraphs": [],
            "questions": questions,
        },
        "converted_text": TABLE_TEXT,
        "provenance": {
            "kind": "tatqa_native",
            "license": "CC-BY-4.0",
            "license_verified": True,
            "source_url": "https://example/tatqa#native-abc-001",
        },
    }


LOOKUP_Q = {
    "uid": "q1",
    "order": 1,
    "question": "What units are the table amounts presented in?",
    "answer": ["millions of U.S. dollars"],
}
NUM_LOOKUP_Q = {
    "uid": "q3",
    "order": 3,
    "question": "What is the Revenue in 2020?",
    "answer": ["$ 1000"],
}
ARITH_Q = {
    "uid": "q2",
    "order": 2,
    "question": "What is the change in Revenue from 2019 to 2020?",
    "answer": 100,
}


# ① 原题直通：零模型调用，question/answer 逐字不改
def test_native_passthrough_zero_model(tmp_path: Path) -> None:
    from openkb_eval.datasets.builder.s2_generate.qad2 import NativeEntry

    case, trace = convert_native_entry(
        NativeEntry.model_validate(_entry([LOOKUP_Q])), "QAD2-0001", "B-X", generated_at=NOW
    )
    assert case.question == LOOKUP_Q["question"]
    assert case.answer_points == ["millions of U.S. dollars"]  # 原值字符串化，不改写
    assert trace.model_calls == 0 and trace.build_method == "s2_native_convert"


# ② 来源标记：human + NATIVE_CONVERTED，不得套用 BEIR_NATIVE
def test_source_marks_not_beir_native() -> None:
    from openkb_eval.datasets.builder.s2_generate.qad2 import NativeEntry

    case, trace = convert_native_entry(
        NativeEntry.model_validate(_entry([LOOKUP_Q])), "QAD2-0001", "B-X", generated_at=NOW
    )
    assert case.source == "human"
    assert trace.dataset_source_mark == QAD2_NATIVE_SOURCE_MARK == "NATIVE_CONVERTED"
    assert trace.dataset_source_mark != "BEIR_NATIVE"


# ③ 域外待核：cross_domain 标签直通但不据此认定域外
def test_external_status_pending() -> None:
    from openkb_eval.datasets.builder.s2_generate.qad2 import NativeEntry

    case, trace = convert_native_entry(
        NativeEntry.model_validate(_entry([LOOKUP_Q])), "QAD2-0001", "B-X", generated_at=NOW
    )
    assert case.scenario == "cross_domain"  # S1 标签原值直通
    assert trace.external_status == ExternalStatus.PENDING_VERIFICATION.value
    assert "被测知识库" in trace.external_check_note and "不据标签认定" in trace.external_check_note


# ④ 表格及上下文保留：converted_text 整体作为 gold 文档，不裁剪；文本答案词边界锚定
def test_table_context_preserved() -> None:
    from openkb_eval.datasets.builder.s2_generate.qad2 import NativeEntry

    case, _ = convert_native_entry(
        NativeEntry.model_validate(_entry([LOOKUP_Q])), "QAD2-0001", "B-X", generated_at=NOW
    )
    assert case.gold_doc_ids == ["native-abc-001"]
    # 证据关联：文本答案逐字存在于 converted_text
    assert case.gold_spans[0].span == "millions of U.S. dollars"
    assert case.gold_spans[0].span in TABLE_TEXT


# ⑤ 数值答案一律不锚定（保守口径）：直取型与算术型均不伪造 span
def test_numeric_answers_never_spanned() -> None:
    from openkb_eval.datasets.builder.s2_generate.qad2 import NativeEntry

    for q in (ARITH_Q, NUM_LOOKUP_Q):
        case, trace = convert_native_entry(
            NativeEntry.model_validate(_entry([q])), "QAD2-0001", "B-X", generated_at=NOW
        )
        assert case.answer_points == [
            str(q["answer"] if not isinstance(q["answer"], list) else q["answer"][0])
        ]
        assert case.gold_spans == []
        assert trace.span_status == "computed_answer_no_literal_span"


# ⑥ paraphrases：原题无改写 → 空数组 + pending 状态（不臆造）
def test_paraphrases_pending_not_fabricated() -> None:
    from openkb_eval.datasets.builder.s2_generate.qad2 import NativeEntry

    case, trace = convert_native_entry(
        NativeEntry.model_validate(_entry([LOOKUP_Q])), "QAD2-0001", "B-X", generated_at=NOW
    )
    assert case.paraphrases == []
    assert trace.paraphrases_status == "pending_native_no_paraphrase"


# ⑦ 难度机械推断：数值型=medium、lookup=easy，依据登记可审计
def test_difficulty_inference() -> None:
    assert infer_difficulty(["$ 1000"]) == ("medium", "inferred_from_answer_kind:arithmetic")
    assert infer_difficulty(["on a gross basis"]) == ("easy", "inferred_from_answer_kind:lookup")
    from openkb_eval.datasets.builder.s2_generate.qad2 import NativeEntry

    _, trace = convert_native_entry(
        NativeEntry.model_validate(_entry([LOOKUP_Q])), "QAD2-0001", "B-X", generated_at=NOW
    )
    assert trace.difficulty_basis.startswith("inferred_from_answer_kind")


# ⑧ 编号：QAD2 前缀、与 QAD1 键空间隔离、只递增不回填
def test_allocator_qad2_namespace(tmp_path: Path) -> None:
    d = tmp_path / "data"
    (d / "old").mkdir(parents=True)
    (d / "old" / "candidates.jsonl").write_text(
        json.dumps({"case": {"case_id": "QAD1-0099"}})
        + "\n"
        + json.dumps({"case": {"case_id": "QAD2-0007"}})
        + "\n",
        encoding="utf-8",
    )
    alloc = new_qad2_allocator([], d)
    assert alloc.next_id() == "QAD2-0008"  # 只递增；QAD1-0099 不影响 QAD2 键空间
    assert (
        CaseIdAllocator.from_existing_ids(["QAD2-0002"], dataset_id="QA-D2").next_id()
        == "QAD2-0003"
    )


# ⑨ QAD2CandidateCase 结构校验：dataset 绑定 / k=5 / span 引用
def test_qad2_case_model_guards() -> None:
    from openkb_eval.datasets.builder.s2_generate.models import QAD2CandidateCase

    base = dict(
        case_id="QAD2-0001",
        dataset_id="QA-D2",
        question="q",
        paraphrases=[],
        gold_doc_ids=["d1"],
        gold_spans=[],
        relevance_grades=[{"doc_id": "d1", "grade": 3}],
        scenario="cross_domain",
        difficulty="easy",
        source="human",
        evaluation_k=5,
    )
    QAD2CandidateCase(**base)  # 合法
    with pytest.raises(ValidationError):
        QAD2CandidateCase(**{**base, "dataset_id": "QA-D1"})
    with pytest.raises(ValidationError):
        QAD2CandidateCase(**{**base, "evaluation_k": 10})
    with pytest.raises(ValidationError):
        QAD2CandidateCase(**{**base, "case_id": "QAD1-0001"})
    with pytest.raises(ValidationError):
        QAD2CandidateCase(**{**base, "gold_spans": [{"doc_id": "other", "span": "x"}]})


# ⑩ 自出题路径：替身正常生成（span 字面校验/预算/指纹/域外待核）
def _budget() -> BudgetConfig:
    return BudgetConfig(
        context_window=10**6,
        max_output_tokens=128000,
        request_max_tokens=4096,
        chars_per_token=2.2,
        margin_ratio=0.1,
        output_limit_param="max_tokens",
    )


class SubProvider:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls = 0

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
        self.calls += 1
        return json.dumps(self.payload, ensure_ascii=False)


GOOD = {
    "status": "generated",
    "question": "What is the Revenue in 2020?",
    "paraphrases": ["State the 2020 revenue.", "Revenue for fiscal 2020?"],
    "gold_span": "$ 1000",
    "answer_points": ["$ 1000"],
    "difficulty": "easy",
}


def test_selfgen_accept_and_fingerprint() -> None:
    provider = SubProvider(GOOD)
    case, outcome = selfgen_one(
        doc_id="doc-t",
        chunk_text=TABLE_TEXT,
        scenario="cross_domain",
        case_id="QAD2-0010",
        batch_id="B-X",
        provider=provider,
        model_name="fake",
        budget_config=_budget(),
    )
    assert outcome["outcome"] == "accepted" and case is not None
    assert case.source == "synthetic" and case.gold_spans[0].span == "$ 1000"
    assert len(outcome["prompt_fingerprint"]) == 64
    assert outcome["external_status"] == ExternalStatus.PENDING_VERIFICATION.value


# ⑪ 自出题：批内精确查重（归一化口径）拦截第二条相同题面
def test_selfgen_intra_batch_dedup() -> None:
    provider = SubProvider(GOOD)
    seen: set[str] = set()
    args = dict(
        doc_id="doc-t",
        chunk_text=TABLE_TEXT,
        scenario="cross_domain",
        batch_id="B-X",
        provider=provider,
        model_name="fake",
        budget_config=_budget(),
        batch_seen=seen,
    )
    _, ok = selfgen_one(case_id="QAD2-0010", **args)
    case2, dup = selfgen_one(case_id="QAD2-0011", **args)
    assert ok["outcome"] == "accepted"
    assert case2 is None and dup["outcome"] == "exact_duplicate_intra_batch"
    assert dup["provider_call"] == 1  # 已调用后判重，非零调用


# ⑫ 自出题：跨运行精确查重复用
def test_selfgen_cross_run_dedup() -> None:

    hist = {}  # 直接构造 registry：题面归一化键 → 历史 case
    from openkb_eval.datasets.builder.s2_generate.generate import normalize_text

    hist[normalize_text(GOOD["question"])] = {"QAD2-0001"}
    provider = SubProvider(GOOD)
    case, outcome = selfgen_one(
        doc_id="doc-t",
        chunk_text=TABLE_TEXT,
        scenario="cross_domain",
        case_id="QAD2-0010",
        batch_id="B-X",
        provider=provider,
        model_name="fake",
        budget_config=_budget(),
        dedup_registry=hist,
    )
    assert case is None and outcome["outcome"] == "exact_duplicate"


# ⑬ 自出题：gold_span 非字面 → 拒收（不放过无证据锚点的候选）
def test_selfgen_span_literal_guard() -> None:
    bad = {**GOOD, "gold_span": "9999 not in chunk"}
    provider = SubProvider(bad)
    case, outcome = selfgen_one(
        doc_id="doc-t",
        chunk_text=TABLE_TEXT,
        scenario="cross_domain",
        case_id="QAD2-0010",
        batch_id="B-X",
        provider=provider,
        model_name="fake",
        budget_config=_budget(),
    )
    assert case is None and outcome["outcome"] == "invalid_payload"


# ⑭ 模板：单跳约束 + 表格值保真规则在模板文本中
def test_prompt_template_rules() -> None:
    prompt = build_qad2_prompt("doc-t", TABLE_TEXT)
    assert "single-hop" in prompt or "Single hop" in prompt
    assert "exactly as in the chunk" in prompt  # 表格单元格/单位/年份保真
    assert TABLE_TEXT in prompt  # chunk 原文完整进入 prompt（不裁剪）


# ===== 来源纠正（需求 88221）：B-11-04 合成夹具 / native_id 优先关联 / 三层门禁 =====

from openkb_eval.datasets.builder.s2_generate.qad2 import (  # noqa: E402
    NativeEntry,
    assert_no_synthetic_as_native,
    delivery_gate,
    link_native_to_chunks,
)

REVISION_DIR = (
    Path(__file__).resolve().parents[2] / "data/s2_integration/qad2_source_revision_20261109"
)


def _chunk(
    doc_id: str,
    chunk_id: str,
    text: str,
    *,
    native_id: str = "",
    kind: str = "tatqa_native",
    classification: str = "public",
) -> dict:
    return {
        "chunk_id": chunk_id,
        "doc_id": doc_id,
        "text": text,
        "provenance": {"kind": kind, "native_id": native_id, "classification": classification},
    }


# ⑮ 合成批次不得冒充官方原生数据：company-NN 序列特征命中；真实 UUID doc 不命中
def test_synthetic_fixture_cannot_impersonate_native() -> None:
    fixture = [
        _chunk(
            "tatqa-tatqa-company-00-2020",
            "tatqa-tatqa-company-00-2020#c1",
            "| | 2020 |",
            kind="beir",
            native_id="",
        )
    ]
    conflicts = assert_no_synthetic_as_native(fixture, batch_label="B-2026-11-04")
    assert (
        len(conflicts) == 1
        and "合成序列特征" in conflicts[0]
        and "不得冒充官方原生" in conflicts[0]
    )

    official = [
        _chunk(
            "tatqa-580668cd-0969-4613-a5a2-1eec42c63c4d",
            "tatqa-580668cd-0969-4613-a5a2-1eec42c63c4d#c141",
            "table text",
            native_id="580668cd-0969-4613-a5a2-1eec42c63c4d",
        )
    ]
    assert assert_no_synthetic_as_native(official, batch_label="B-2026-11-14") == []

    synthetic_native = [
        _chunk("doc-x", "doc-x#c1", "t", native_id="n1", classification="synthetic")
    ]
    conflicts2 = assert_no_synthetic_as_native(synthetic_native, batch_label="X")
    assert len(conflicts2) == 1 and "classification=synthetic" in conflicts2[0]


# ⑯ native_id 优先关联：重切分全文不等仍可关联（修正"无映射"误判）；未命中给具体缺项
def test_native_id_link_despite_reshaping() -> None:
    entry = NativeEntry.model_validate(_entry([LOOKUP_Q]))
    # chunk 文本与 converted_text 不逐字相等（重切分+去标记），但 native_id 相同
    reshaped = [
        _chunk(
            "tatqa-580668cd-x",
            "tatqa-580668cd-x#c1",
            "table row Revenue $ 1000 (reshaped)",
            native_id=entry.native_id,
        ),
    ]
    rep = link_native_to_chunks(entry, {"B-2026-11-14": reshaped})
    assert rep["basis"] == "native_id_exact+content_substring"
    assert rep["matched_batch"] == "B-2026-11-14"
    assert rep["linked_chunks"] == ["tatqa-580668cd-x#c1"]

    miss = link_native_to_chunks(
        entry, {"B-2026-11-09": [_chunk("finqa-d", "finqa-d#c1", "t", native_id="ADI/x")]}
    )
    assert miss["basis"] == "not_found_in_batches"
    assert miss["missing"][0]["field"] == "provenance.native_id"
    assert (
        miss["missing"][0]["entry"] == entry.native_id
        and miss["missing"][0]["batch"] == "B-2026-11-09"
    )


# ⑰ 三层门禁：接口测试通过 ≠ 来源核验通过 ≠ 正式交付通过；缺 paraphrases 阻断正式交付
#    88222：官方字节比对/可信回执缺 → source_verified 保持 False（pending，不得写 passed）
def test_delivery_gate_three_levels() -> None:
    case, trace = convert_native_entry(
        NativeEntry.model_validate(_entry([LOOKUP_Q])), "QAD2-0100", "B-X", generated_at=NOW
    )
    assert trace.source_verification_status == "pending"
    gate = delivery_gate(trace)
    assert gate == {"interface_ok": True, "source_verified": False, "formal_ok": False}
    # 仅完成 native_id 关联与包内证据核对：官方比对/回执缺 → 仍 False
    trace.source_verification_checklist.update(
        {"native_id_linked": True, "package_evidence_checked": True}
    )
    assert delivery_gate(trace)["source_verified"] is False
    # 状态写 verified 但清单不全：门禁仍拒绝（防"先写状态后补证据"）
    trace.source_verification_status = "verified"
    assert delivery_gate(trace)["source_verified"] is False
    # 四项全齐才通过
    trace.source_verification_checklist.update(
        {"official_byte_comparison": True, "trusted_receipt": True}
    )
    assert delivery_gate(trace)["source_verified"] is True
    # 原题无改写：paraphrases 空 → 正式交付阻断，不得以空数组宣称合规
    assert trace.formal_delivery_status == "blocked_paraphrases_missing"
    assert delivery_gate(trace)["formal_ok"] is False
    trace.formal_delivery_status = "ready"  # 人工补齐改写后才会置 ready
    assert delivery_gate(trace)["formal_ok"] is True


# ⑱ 修订产物回归：脱钩 B-11-04、来源登记、三层门禁与更正清单在册
def test_source_revision_artifacts() -> None:
    summary_p = REVISION_DIR / "native_converted_r1/summary.json"
    if not summary_p.exists():
        pytest.skip("来源修订产物尚未生成")
    s = json.loads(summary_p.read_text(encoding="utf-8"))
    assert s["model_calls"] == 0
    assert any("B-2026-11-04" in c and "合成演示" in c for c in s["corrections"])
    assert any("B-2026-11-03" in c and "旧滑窗" in c for c in s["corrections"])
    assert any("NATIVE_CONVERTED" in c and "内部" in c for c in s["corrections"])
    # B-11-04 冒充检查命中 10；官方三批 0 冲突
    assert s["batch_verification"]["B-2026-11-04"]["synthetic_impersonation_conflicts"] == 10
    for b in ("B-2026-11-09", "B-2026-11-10", "B-2026-11-14"):
        assert s["batch_verification"][b]["synthetic_impersonation_conflicts"] == 0
    # 两条 entry：native_id 命中官方批（修正上一轮"无映射"结论）
    links = {r["native_id"]: r for r in s["native_id_link_reports"]}
    for nid in ("580668cd-0969-4613-a5a2-1eec42c63c4d", "a3886f14-c6e4-4b79-a79e-030bd0d5a76a"):
        assert links[nid]["matched_batch"] in ("B-2026-11-10", "B-2026-11-14")
        assert links[nid]["linked_chunks"]
    # 三层门禁（88222 统一）：native_id 关联+包内证据已完成，但官方字节比对/
    # 可信回执缺 → source_verified=False（pending）；正式交付仍阻断
    assert all(
        g == {"interface_ok": True, "source_verified": False, "formal_ok": False}
        for g in s["delivery_gates"]
    )
    assert "pending" in s.get("source_status_note", "") and "不写 passed" in s["source_status_note"]
    # 两题剩余字段清单在册（一次性对接）
    rem = s["remaining_fields_by_case"]
    assert [x["case_id"] for x in rem] == ["QAD2-0004", "QAD2-0005"]
    for item in rem:
        fields = {f["field"] for f in item["remaining"]}
        assert {
            "paraphrases",
            "source.official_byte_comparison",
            "source.trusted_receipt",
            "formal_source_enum",
            "external_status",
        } <= fields


# ===== 判据关联（需求 88715 块三）：四类题型 + r2 产物回归 =====

from openkb_eval.datasets.builder.s2_generate.qad2 import (  # noqa: E402
    extract_judgment,
    locate_judgment_evidence,
)

RECEIPT_DIR = REVISION_DIR / "source_receipt_chenyu_20261110"


# ⑲ span（数值直取）：判据确认后数值也锚定（词边界，防子串误锚）
def test_judgment_span_numeric_anchored() -> None:
    jd = {
        "answer_type": "span",
        "answer_from": "table",
        "derivation": "",
        "req_comparison": False,
        "scale": "million",
        "rel_paragraphs": [],
    }
    loc = locate_judgment_evidence(
        jd, ["$216.0"], "| Income before income taxes | $216.0 | $160.2 |"
    )
    assert loc["span_status"] == "literal_span_linked_by_judgment"
    assert loc["spans"] == [{"span": "$216.0"}]


# ⑳ arithmetic：不硬找原文 span；derivation 操作数核对登记
def test_judgment_arithmetic_no_span() -> None:
    jd = {
        "answer_type": "arithmetic",
        "answer_from": "table",
        "derivation": "963+697",
        "req_comparison": False,
        "scale": "million",
        "rel_paragraphs": [],
    }
    loc = locate_judgment_evidence(jd, ["1660"], "| purchased | $963 | $697 |")
    assert loc["spans"] == []
    assert loc["span_status"] == "arithmetic_no_literal_span_by_judgment"
    ops = {o["operand"]: o["found_in_evidence"] for o in loc["comparison_operands_check"]}
    assert ops == {"963": True, "697": True}  # 操作数可核对，但不充当答案 span


# ㉑ multi-span 多锚；req_comparison 比较操作数核对
def test_judgment_multispan_and_comparison() -> None:
    jd = {
        "answer_type": "multi-span",
        "answer_from": "table-text",
        "derivation": "",
        "req_comparison": False,
        "rel_paragraphs": ["2"],
    }
    loc = locate_judgment_evidence(jd, ["Domestic", "Foreign"], "| Domestic | x | Foreign | 11.8 |")
    assert [s["span"] for s in loc["spans"]] == ["Domestic", "Foreign"]
    jd2 = {
        "answer_type": "span",
        "answer_from": "table",
        "derivation": "19.9>14.2>11.8",
        "req_comparison": True,
        "rel_paragraphs": [],
    }
    loc2 = locate_judgment_evidence(jd2, ["2018"], "| 2019 | 2018 | 2017 | 11.8 | 19.9 | 14.2 |")
    assert loc2["spans"] == [{"span": "2018"}]
    assert all(o["found_in_evidence"] for o in loc2["comparison_operands_check"])


# ㉒ 判据字段原样提取（七字段齐全，不改名不改值）
def test_extract_judgment_fields_verbatim() -> None:
    q = {
        "uid": "u1",
        "order": 1,
        "question": "q",
        "answer": ["a"],
        "derivation": "1+2",
        "answer_type": "arithmetic",
        "answer_from": "table",
        "rel_paragraphs": ["2"],
        "req_comparison": True,
        "scale": "percent",
    }
    jd = extract_judgment(q)
    assert jd == {
        "uid": "u1",
        "answer_type": "arithmetic",
        "answer_from": "table",
        "derivation": "1+2",
        "scale": "percent",
        "req_comparison": True,
        "rel_paragraphs": ["2"],
    }


# ㉓ r1.1 产物回归（88715 判据关联并入 r1，修订历史由 git 承载）：
#    判据入档、span 重定位、门禁全保持、附件归档在册
def test_judgment_receipt_r11_artifacts() -> None:
    r1p = REVISION_DIR / "native_converted_r1/candidates.jsonl"
    if not r1p.exists():
        pytest.skip("来源修订产物尚未生成")
    recs = [json.loads(x) for x in r1p.read_text(encoding="utf-8").splitlines() if x.strip()]
    by_id = {r["case"]["case_id"]: r for r in recs}
    assert set(by_id) == {"QAD2-0004", "QAD2-0005"}
    for new in recs:
        t = new["trace"]
        for f in (
            "uid",
            "answer_type",
            "answer_from",
            "derivation",
            "scale",
            "req_comparison",
            "rel_paragraphs",
        ):
            assert f in t["judgment"], f
        assert t["source_verification_status"] == "pending"  # 门禁不解除
        assert t["formal_delivery_status"] == "blocked_paraphrases_missing"
        assert t["external_status"] == "pending_verification"
        assert new["delivery_gate"] == {
            "interface_ok": True,
            "source_verified": False,
            "formal_ok": False,
        }
        assert t["judgment_source"]["sha256"] and len(t["judgment_source"]["sha256"]) == 64
        assert t["judgment_evidence_location"]["evidence_chunks"]
    assert by_id["QAD2-0005"]["case"]["gold_spans"][0]["span"] == "$216.0"
    assert by_id["QAD2-0004"]["trace"]["judgment"]["answer_from"] == "text"
    assert by_id["QAD2-0004"]["trace"]["span_status"] == "literal_span_linked_by_judgment"
    summary = json.loads(
        (REVISION_DIR / "native_converted_r1/summary.json").read_text(encoding="utf-8")
    )
    recv = summary["attachment_receipt"]["files"]
    assert len(recv) == 2 and all(len(f["sha256"]) == 64 for f in recv)
    for f in recv:
        assert (RECEIPT_DIR / f["file"]).exists()
    reg = {e["native_id"][:8]: e for e in summary["judgment_registry"]}
    assert set(reg) == {"580668cd", "a3886f14"}
    assert all(len(e["questions"]) == 6 for e in reg.values())


# ===== 88774：来源分离记录 + 改写草案（r1.2）=====


# ㉔ 原题与改写来源分离：origin_question 保留 TAT-QA 事实；改写单独 provenance
def test_origin_and_paraphrases_separated() -> None:
    r1p = REVISION_DIR / "native_converted_r1/candidates.jsonl"
    if not r1p.exists():
        pytest.skip("来源修订产物尚未生成")
    recs = [json.loads(x) for x in r1p.read_text(encoding="utf-8").splitlines() if x.strip()]
    for rec in recs:
        t = rec["trace"]
        oq = t["origin_question"]
        assert oq["dataset"] == "TAT-QA" and oq["license"] == "CC-BY-4.0"
        assert oq["pinned_commit"].startswith("ec12a30c")
        assert oq["question_uid"] == t["judgment"]["uid"]  # 原题 UID 与判据一致
        # 原题不被标成模型生成：case.source=human（原题人工标注）
        assert rec["case"]["source"] == "human"
        # 改写草案：2-3 条、人工 provenance（model=None）、待审状态
        drafts = t["paraphrases_draft"]
        assert 2 <= len(drafts) <= 3
        for d in drafts:
            assert d["provenance"]["model"] is None
            assert d["provenance"]["status"] == "pending_review"
            assert d["provenance"]["template_version"] is None
            assert "preserved" in d  # 公司/年份/指标/单位/比较方向保留说明
        # 正式字段保持空（草案待审不入 case.paraphrases）；门禁全部不解除
        assert rec["case"]["paraphrases"] == []
        assert t["paraphrases_status"] == "draft_pending_review"
        assert t["formal_delivery_status"] == "blocked_paraphrases_missing"
        assert t["source_verification_status"] == "pending"
        assert t["external_status"] == "pending_verification"
        # 显式版本链（r1.1 判据关联 → r1.2 来源分离+草案）
        versions = [c["version"] for c in t["revision_chain"]]
        assert versions == ["r1.1", "r1.2"]
