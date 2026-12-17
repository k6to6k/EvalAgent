"""D3 真实生成入口离线回归（需求 88885）：测试替身，零真实模型调用。

覆盖：prompt 纯净性（不含人工参考问题/答案/推理链）、替身正常解析、
解析失败/证据未命中/夹带拦截的失败反馈与留痕、预算路径、3 条种子的
实际请求上限（每种子 1 次请求）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig
from openkb_eval.datasets.builder.s2_generate.qad3 import (
    assert_prompt_carries_no_reference,
    build_qad3_gen_prompt,
    run_qad3_generation,
)

REPO = Path(__file__).resolve().parents[2]
BR = REPO / "data/s2_integration/qad3_bridge_selfauthored_20261110"

DOC_A = "员工岗位等级对照表。张伟的岗位等级为 M5 级。李娜的岗位等级为 M3 级。"
DOC_B = "差旅交通标准按岗位等级执行。M3 级员工可乘坐高铁二等座。M5 级员工可乘坐高铁一等座。"

#: 参考样例（人工）字段——用于防夹带反断言；本身绝不进入模型输入
REFERENCE = [
    {
        "question": "员工张伟出差乘坐高铁时，按公司标准可乘坐什么座位等级？",
        "final_answer": "张伟出差乘坐高铁时可乘坐高铁一等座",
        "hops": [
            {
                "sub_question": "员工张伟的岗位等级是什么？",
                "step_result": "张伟的岗位等级为 M5 级",
                "evidence_span": "张伟的岗位等级为 M5 级",
            }
        ],
    },
]


def _budget() -> BudgetConfig:
    return BudgetConfig(
        context_window=10**6,
        max_output_tokens=128000,
        request_max_tokens=4096,
        chars_per_token=2.2,
        margin_ratio=0.1,
        output_limit_param="max_tokens",
    )


class Stub:
    def __init__(self, payload) -> None:
        self.payload = payload
        self.calls = 0

    def complete(self, prompt, *, model, temperature, seed):
        self.calls += 1
        return (
            self.payload
            if isinstance(self.payload, str)
            else json.dumps(self.payload, ensure_ascii=False)
        )


GOOD = {
    "status": "generated",
    "question": "李娜出差乘坐高铁时按公司标准可乘坐什么座位等级？",
    "hops": [
        {
            "step": 1,
            "doc": "A",
            "sub_question": "李娜的岗位等级是什么？",
            "evidence_span": "李娜的岗位等级为 M3 级",
            "step_result": "李娜为 M3 级",
            "evidence_location": "paragraph order=1",
        },
        {
            "step": 2,
            "doc": "B",
            "sub_question": "M3 级员工乘高铁可坐什么座位？",
            "evidence_span": "M3 级员工可乘坐高铁二等座",
            "step_result": "M3 级可乘坐高铁二等座",
            "evidence_location": "paragraph order=2",
        },
    ],
    "bridge_explanation": "hop1 在 docA 解析李娜的岗位等级（M3），hop2 以 M3 为键在 docB 差旅标准表命中座位等级。",
    "final_answer": "李娜出差乘坐高铁时可乘坐高铁二等座",
}


# ① prompt 纯净性：只含文档/种子/生成要求，不含人工参考问题/答案/推理链
def test_prompt_purity() -> None:
    prompt = build_qad3_gen_prompt("SEED-X", "docA", DOC_A, "docB", DOC_B)
    assert "SEED-X" in prompt and DOC_A in prompt and DOC_B in prompt
    # 参考样例字段与文档原文重合的部分放行（span 取自文档，模型本可见）
    assert_prompt_carries_no_reference(prompt, REFERENCE, doc_texts=[DOC_A, DOC_B])
    # 人工新增题面/答案进入 prompt → 拒绝
    smuggled = prompt + REFERENCE[0]["final_answer"]
    with pytest.raises(ValueError, match="夹带"):
        assert_prompt_carries_no_reference(smuggled, REFERENCE, doc_texts=[DOC_A, DOC_B])
    # 人工子问题（非文档子串）→ 拒绝
    smuggled2 = prompt + REFERENCE[0]["hops"][0]["sub_question"]
    with pytest.raises(ValueError, match="hops"):
        assert_prompt_carries_no_reference(smuggled2, REFERENCE, doc_texts=[DOC_A, DOC_B])


# ② 替身正常生成：解析+程序核对+case 构造；语义留给 S3（metadata 标注）
def test_stub_generation_accepted() -> None:
    provider = Stub(GOOD)
    case, outcome = run_qad3_generation(
        seed_id="SEED-X",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0100",
        reference_samples=REFERENCE,
    )
    assert outcome["outcome"] == "accepted" and case is not None
    assert provider.calls == 1
    assert case.gold_doc_ids == ["docA", "docB"]
    assert case.metadata["semantic_check"] == "left_to_S3"


# ③ 解析失败：JSON 坏 → parse_failed_syntax（91819 细分类），完整留痕
def test_parse_failure_feedback() -> None:
    provider = Stub("not-json{{{")
    case, outcome = run_qad3_generation(
        seed_id="SEED-X",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0100",
    )
    assert case is None and outcome["outcome"] == "parse_failed_syntax"
    assert outcome["provider_call"] == 1 and "detail" in outcome
    assert outcome["classification"] == "parse_failed_syntax"
    assert outcome["raw_response_full"] == "not-json{{{"


# ④ 证据未逐字命中 → evidence_not_found 拒收留痕
def test_evidence_not_found_feedback() -> None:
    bad = {
        **GOOD,
        "hops": [
            {**GOOD["hops"][0], "evidence_span": "张伟是 M9 级（不存在的原文）"},
            GOOD["hops"][1],
        ],
    }
    provider = Stub(bad)
    case, outcome = run_qad3_generation(
        seed_id="SEED-X",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0100",
    )
    assert case is None and outcome["outcome"] == "evidence_not_found"


# ⑤ 防夹带运行时拦截：人工新增值出现在 prompt → provider 调用前拦截（0 次调用）
def test_smuggling_blocked_pre_call() -> None:
    provider = Stub(GOOD)
    # 人工值=prompt 必含的模板指令文本（非文档子串）→ 视为参考内容污染输入
    template_line = "You are constructing one 2-hop retrieval question for QA-D3"
    case, outcome = run_qad3_generation(
        seed_id="SEED-X",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0100",
        reference_samples=[{"question": "", "final_answer": template_line, "hops": []}],
    )
    assert case is None and outcome["outcome"] == "reference_smuggled"
    assert outcome["provider_call"] == 0 and provider.calls == 0
    # 对照：文档原文重合值（DOC_A 片段）放行，不拦截
    case2, outcome2 = run_qad3_generation(
        seed_id="SEED-X",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0100",
        reference_samples=[{"question": "", "final_answer": DOC_A, "hops": []}],
    )
    assert outcome2["outcome"] == "accepted" and case2 is not None


# ⑥ 预算阻断路径（小窗口 → budget_blocked，零调用）
def test_budget_blocked_zero_call() -> None:
    tiny = BudgetConfig(
        context_window=100,
        max_output_tokens=50,
        request_max_tokens=50,
        chars_per_token=2.2,
        margin_ratio=0.1,
        output_limit_param="max_tokens",
    )
    provider = Stub(GOOD)
    case, outcome = run_qad3_generation(
        seed_id="SEED-X",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=provider,
        model_name="stub",
        budget_config=tiny,
        case_id="QAD3-0100",
    )
    assert case is None and outcome["outcome"] == "budget_blocked"
    assert outcome["provider_call"] == 0 and provider.calls == 0


# ⑦ 3 条种子请求上限：每种子恰好 1 次请求（成功/失败均不重试），3 种子上限 3
def test_three_seed_request_cap() -> None:
    if not (BR / "seed_queue.jsonl").exists():
        pytest.skip("自编桥接语料尚未生成")
    seeds = [
        json.loads(x)
        for x in (BR / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    texts = {}
    for line in (BR / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
        c = json.loads(line)
        texts[c["chunk_id"]] = c["text"]
    provider = Stub(GOOD)  # 文档不同也无妨——失败路径同样计 1 次请求
    total_calls = 0
    for i, s in enumerate(seeds):
        a, b = s["chunk_ids"]
        _, outcome = run_qad3_generation(
            seed_id=s["seed_id"],
            doc_a_id=a.split("#")[0],
            doc_a_text=texts[a],
            doc_b_id=b.split("#")[0],
            doc_b_text=texts[b],
            provider=provider,
            model_name="stub",
            budget_config=_budget(),
            case_id=f"QAD3-02{i:02d}",
            reference_samples=REFERENCE,
        )
        assert outcome["provider_call"] <= 1  # 每种子 ≤1 次
        total_calls += outcome["provider_call"]
    assert total_calls <= len(seeds) == 3  # 3 条种子实际上限 = 3 次请求


# ===== 91339：失败路径完整可追溯（长/空响应替身验证）=====


# ⑨ 长响应（>256 字节）解析失败：完整内容+位置+report 全部落盘可追溯
def test_long_response_failure_fully_traceable() -> None:
    long_bad = "x" * 5000  # 5000 字节非 JSON 长文本（远超 256）
    provider = Stub(long_bad)
    case, outcome = run_qad3_generation(
        seed_id="S",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0100",
    )
    assert case is None and outcome["outcome"] == "parse_failed_syntax"
    assert outcome["raw_response_full"] == long_bad  # 完整内容（非截断）
    assert len(outcome["raw_response_full"]) == 5000
    assert outcome["raw_head_repr"] == repr(long_bad[:256])  # 摘要仅展示用
    assert outcome["parse_error_position"]["pos"] == 0  # 精确异常位置


# ⑩ 空响应：empty_content 单独分类（不抛异常，完整留痕）
def test_empty_response_failure_traceable() -> None:
    provider = Stub("")
    case, outcome = run_qad3_generation(
        seed_id="S",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0100",
    )
    assert case is None and outcome["outcome"] == "empty_content"
    assert outcome["raw_response_full"] == ""
    assert outcome["classification"] == "empty_content"
    assert outcome["provider_report"] is None  # Stub 无 last_call_report → None（不臆造）


# ⑪ 凭据不落盘：失败留痕不含 api_key/base_url 字段
def test_no_credentials_in_failure_trace() -> None:
    provider = Stub("not json")
    _, outcome = run_qad3_generation(
        seed_id="S",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0100",
    )
    blob = json.dumps(outcome)
    for banned in ("api_key", "base_url", "API_KEY"):
        assert banned not in blob, banned
