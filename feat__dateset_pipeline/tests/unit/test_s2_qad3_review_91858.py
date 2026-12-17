"""D3 复核回归（需求 91858）：两项离线核查的修复验证，零真实模型调用。

覆盖：
① QAD3-0011 形态（答案「总经理」逐字出现于规则文档，但题面只含项目代号、
   必须先跳映射文档）——字面出现仅提示不阻断；引用/结构错误仍可阻断；
   单文档是否足够作答交 S3（不在本层判定）。
② 编号登记覆盖已分配失败记录（provider_calls/summary.outcomes）与撞号
   登记新号（id_collision_registry.json），失败编号不再被重新分配。
"""

from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig
from openkb_eval.datasets.builder.s2_generate.qad3 import (
    build_qad3_allocator,
    literal_leak_hints,
    run_qad3_generation,
    scan_qad3_allocated_ids,
    validate_multihop,
)

REPO = Path(__file__).resolve().parents[2]
SI = REPO / "data/s2_integration"
RUN = SI / "qad3_selected4_real_run"

# ===== ① QAD3-0011 真实形态（需求 91858 核查①结论：疑似机械误拒）=====

DOC_A_11 = "项目分类目录。项目 PRJ-2026-Alpha 属于重大专项类。项目 PRJ-2026-Beta 属于常规业务类。每个项目有且仅有一个类别。"
DOC_B_11 = "立项审批权限按项目类别执行。重大专项类项目由总经理审批。常规业务类项目由部门负责人审批。类别之间审批人互不适用。"

#: 本轮 QAD3-0011 的模型响应原文（status=generated；原判定 literal_leak_or_chain）
RESPONSE_0011 = {
    "status": "generated",
    "question": "项目 PRJ-2026-Alpha 的立项审批权限归谁？",
    "hops": [
        {
            "step": 1,
            "doc": "A",
            "sub_question": "项目 PRJ-2026-Alpha 属于哪个项目类别？",
            "evidence_span": "项目 PRJ-2026-Alpha 属于重大专项类",
            "evidence_location": "paragraph order=1",
            "step_result": "PRJ-2026-Alpha = 重大专项类",
        },
        {
            "step": 2,
            "doc": "B",
            "sub_question": "重大专项类项目由谁审批？",
            "evidence_span": "重大专项类项目由总经理审批",
            "evidence_location": "paragraph order=1",
            "step_result": "重大专项类 → 总经理审批",
        },
    ],
    "bridge_explanation": "Hop 1 从 Document A 取得 PRJ-2026-Alpha 的类别（重大专项类），该类别作为桥接键在 Document B 中命中审批权限规则。",
    "final_answer": "总经理",
}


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

    def complete(self, prompt, *, model, temperature, seed):
        return json.dumps(self.payload, ensure_ascii=False)


# ①a 答案在规则文档中、但必须结合映射文档 → 不再拒收：accepted + 提示
def test_answer_in_rule_doc_with_mapping_bridge_accepted_with_hint() -> None:
    provider = Stub(RESPONSE_0011)
    case, outcome = run_qad3_generation(
        seed_id="SEED-000003",
        doc_a_id="pm-project-category",
        doc_a_text=DOC_A_11,
        doc_b_id="approval-by-category",
        doc_b_text=DOC_B_11,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0011",
    )
    # 修正前该形态为 literal_leak_or_chain 拒收（QAD3-0011 实际发生）
    assert outcome["outcome"] == "accepted" and case is not None
    assert "总经理" in DOC_B_11  # 答案字面确在规则文档
    assert outcome.get("literal_leak_hint")  # 仅提示
    assert "总经理" in outcome["literal_leak_hint"]
    assert case.metadata["literal_leak_hint"].startswith("literal_leak_hint")
    assert case.metadata["semantic_check"] == "left_to_S3"  # 单文档可答性交 S3
    # 独立复核：结构层全过、提示层命中
    texts = {"pm-project-category": DOC_A_11, "approval-by-category": DOC_B_11}
    assert validate_multihop(case, texts) == []
    assert len(literal_leak_hints(case, texts)) == 1


# ①b 对照：明确的引用/结构错误仍阻断（防降级扩大化）
def test_evidence_and_structure_errors_still_block() -> None:
    bad = json.loads(json.dumps(RESPONSE_0011))
    bad["hops"][0]["evidence_span"] = "项目 PRJ-2026-Alpha 属于战略类（不在原文）"
    _, outcome = run_qad3_generation(
        seed_id="S",
        doc_a_id="pm-project-category",
        doc_a_text=DOC_A_11,
        doc_b_id="approval-by-category",
        doc_b_text=DOC_B_11,
        provider=Stub(bad),
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0011",
    )
    assert outcome["outcome"] == "evidence_not_found"  # 引用错误仍阻断
    # 链式引用断链（子问题不引用上一跳结论）→ structural_check_failed
    chain_break = json.loads(json.dumps(RESPONSE_0011))
    chain_break["hops"][0]["step_result"] = "PRJ-2026-Alpha = 重大专项类，预算为一千五百元"
    chain_break["hops"][1]["sub_question"] = "常规业务类项目由谁审批？"  # 未引用"一千五百元"
    _, outcome2 = run_qad3_generation(
        seed_id="S",
        doc_a_id="pm-project-category",
        doc_a_text=DOC_A_11,
        doc_b_id="approval-by-category",
        doc_b_text=DOC_B_11,
        provider=Stub(chain_break),
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-0011",
    )
    assert outcome2["outcome"] == "structural_check_failed"
    assert "疑似并列" in outcome2["detail"]


# ①c 本轮真实留痕复核：QAD3-0011 原判定与完整响应保留（不改历史数据）
def test_qad3_0011_original_record_preserved() -> None:
    s = json.loads((RUN / "summary.json").read_text(encoding="utf-8"))
    o = next(x for x in s["outcomes"] if x["case_id"] == "QAD3-0011")
    assert o["outcome"] == "literal_leak_or_chain"  # 原判定原样保留
    assert o["classification"] == "ok_plain_json"
    assert o["raw_response_full"] and o["provider_report"]["finish_reason"] == "stop"


# ===== ② 编号登记覆盖失败记录（需求 91858 核查②）=====


# ②a 合成根：仅有失败留痕（无 candidates）→ 失败编号不被重新分配
def test_failed_allocations_are_registered(tmp_path: Path) -> None:
    (tmp_path / "runA").mkdir()
    (tmp_path / "runA" / "provider_calls_sanitized.jsonl").write_text(
        json.dumps(
            {
                "seed_id": "SEED-000003",
                "case_id": "QAD3-0009",
                "outcome": "parse_failed_truncation_suspect",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "runA" / "summary.json").write_text(
        json.dumps(
            {
                "outcomes": [
                    {
                        "seed": "SEED-000001",
                        "case_id": "QAD3-0007",
                        "outcome": "parse_failed_syntax",
                    },
                    {"seed": "SEED-000002", "case_id": "QAD3-0008", "outcome": "accepted"},
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = scan_qad3_allocated_ids(tmp_path)
    assert {"QAD3-0007", "QAD3-0008", "QAD3-0009"} <= set(reg)  # 失败编号同样占号
    alloc = build_qad3_allocator(tmp_path)
    first = alloc.next_id()
    assert first == "QAD3-0010"  # 跳过 0007-0009


# ②b 撞号登记新号（r1 改号 0013）同样占号
def test_collision_registry_new_id_registered(tmp_path: Path) -> None:
    (tmp_path / "runB").mkdir()
    (tmp_path / "runB" / "id_collision_registry.json").write_text(
        json.dumps({"entries": [{"case_id": "QAD3-0009", "new_case_id": "QAD3-0013"}]}),
        encoding="utf-8",
    )
    reg = scan_qad3_allocated_ids(tmp_path)
    assert "QAD3-0013" in reg
    assert build_qad3_allocator(tmp_path).next_id() == "QAD3-0014"


# ②c 真实数据回归：s2_integration 下首轮失败编号 0007/0009 均在登记，
#     撞号 r1 新号 0013 在登记 → 下一可用号为 0014（不再重分配 0009）
def test_real_data_registry_regression() -> None:
    if not (RUN / "id_collision_registry.json").exists():
        import pytest

        pytest.skip("撞号登记尚未生成")
    reg = scan_qad3_allocated_ids(SI)
    assert "QAD3-0007" in reg  # 仅存在于首轮失败留痕
    assert len(reg["QAD3-0009"]) >= 2  # 双分配（首轮失败 + 本轮 accepted）
    assert "QAD3-0013" in reg  # r1 改号新号
    assert build_qad3_allocator(SI).next_id() == "QAD3-0014"
