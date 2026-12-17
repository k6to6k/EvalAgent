"""D3 首轮 S3 交接包回归（需求 91248）：零模型调用。

覆盖：v0.2 模板新规则（拒绝路径/桥接必填/定位字段）、交接包字段齐备
（逐跳简短事实/引文/定位/桥接/文档指纹/脱敏调用记录/模板与 diff）、
请求口径（本轮真实 HTTP 0 ≤ 3）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig
from openkb_eval.datasets.builder.s2_generate.qad3 import (
    QAD3_GEN_TEMPLATE,
    QAD3_GEN_TEMPLATE_VERSION,
    build_qad3_gen_prompt,
    run_qad3_generation,
)

REPO = Path(__file__).resolve().parents[2]
HO = REPO / "data/s3_handover/QA-D3_bridge_round1_20261114"

DOC_A = "员工岗位等级对照表。张伟的岗位等级为 M5 级。李娜的岗位等级为 M3 级。"
DOC_B = "差旅交通标准按岗位等级执行。M3 级员工可乘坐高铁二等座。M5 级员工可乘坐高铁一等座。"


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
    "bridge_explanation": "hop1 在 docA 解析李娜的岗位等级（M3），hop2 以 M3 为键查 docB。",
    "final_answer": "李娜出差乘坐高铁时可乘坐高铁二等座",
}


# ① v0.2 模板规则在正文：两文档必要事实/不泄露桥接/不拼题/允许拒绝
def test_template_v020_rules_present() -> None:
    t = QAD3_GEN_TEMPLATE
    assert "BOTH documents must each supply a necessary fact" in t
    assert "must NOT reveal the bridging concept" in t
    assert "Do NOT join two independent questions" in t
    assert '"status": "refused"' in t
    assert "evidence_location" in t and "bridge_explanation" in t
    assert QAD3_GEN_TEMPLATE_VERSION == "0.2.0-pre-real"


# ② 模板不含参考样例人工内容（防夹带不回归）
def test_template_carries_no_reference() -> None:
    prompt = build_qad3_gen_prompt("S", "a", DOC_A, "b", DOC_B)
    for banned in (
        "员工张伟出差乘坐高铁时",
        "张伟出差乘坐高铁时可乘坐高铁一等座",
        "SRV-01",
        "PRJ-2026-Alpha",
        "每季度巡检",
        "总经理审批",
    ):
        assert banned not in prompt, banned


# ③ 合法拒绝路径：refused + reason → model_refused 留痕（provider_call=1 真实发生）
def test_model_refused_path() -> None:
    provider = Stub({"status": "refused", "reason": "Document B alone answers the question"})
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
    assert case is None and outcome["outcome"] == "model_refused"
    assert "alone answers" in outcome["detail"] and outcome["provider_call"] == 1


# ④ 桥接说明必填：缺失 → invalid_structure（0.2.0）
def test_bridge_explanation_required() -> None:
    bad = {k: v for k, v in GOOD.items() if k != "bridge_explanation"}
    provider = Stub(bad)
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
    assert case is None and outcome["outcome"] == "invalid_structure"
    assert "bridge_explanation" in outcome["detail"]


# ⑤ 成功路径携带定位与桥接（替身）
def test_accepted_carries_locations_and_bridge() -> None:
    provider = Stub(GOOD)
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
    assert outcome["outcome"] == "accepted" and case is not None
    assert outcome["bridge_explanation"] and len(outcome["evidence_locations"]) == 2
    assert case.metadata["evidence_locations"][0] == "paragraph order=1"


# ⑥ 交接包回归：S3 要求字段逐项在册
def test_handover_package_fields() -> None:
    cands = HO / "candidates.jsonl"
    if not cands.exists():
        pytest.skip("D3 首轮交接包尚未生成")
    recs = [json.loads(x) for x in cands.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert [r["case"]["case_id"] for r in recs] == ["QAD3-0004", "QAD3-0005", "QAD3-0006"]
    for rec in recs:
        t = rec["trace"]
        he = t["handover_enrichment"]
        # 逐跳：简短事实、doc_id、chunk_id、逐字引文、定位
        for hop in he["hops"]:
            for f in ("step", "doc_id", "chunk_id", "short_fact", "verbatim_quote", "location"):
                assert hop.get(f), (rec["case"]["case_id"], f)
            # 逐字引文真实在文档原文中
            doc = next(d for d in t["documents"] if d["doc_id"] == hop["doc_id"])
            assert hop["verbatim_quote"] in doc["text"]
            assert doc["text"].find(hop["verbatim_quote"]) == hop["location"]["offset"]
        # 桥接说明 + 答案要点可分别核验
        assert he["bridge_explanation"] and len(he["answer_points"]) == 3
        # 两份完整文档及指纹
        assert len(t["documents"]) == 2
        for d in t["documents"]:
            assert len(d["sha256"]) == 64 and d["text"] and d["provenance"]
        # 运行身份与脱敏调用记录
        assert t["seed_id"] and t["batch_id"] and t["run_id"] is None
        assert t["template_version"] == "0.2.0-pre-real"
        assert t["model_name"] is None and t["model_calls"] == 0
        assert "0/3" in t["sanitized_call_log"]
        # 测试标记 + 语义边界声明
        assert t["is_test_output"] is True and "结构校验通过" in t["semantic_note"]
    s = json.loads((HO / "summary.json").read_text(encoding="utf-8"))
    assert s["real_http_requests"] == 0 and s["request_cap"] == 3 and s["sdk_retries"] == 0
    assert len(s["v020_changes"]) == 6
    assert (HO / "template/qa_d3_multihop_gen_v0.2.0.txt").exists()
    diff = (HO / "template/template_diff_vs_e4ed4ab.patch").read_text(encoding="utf-8")
    assert "BOTH documents" in diff and "refused" in diff  # diff 实际覆盖 0.2.0 新规则


# ===== 91266：来源澄清与待执行状态 =====


# ⑦ 3 题为人工参考样例：非测试替身输出、非模型生成候选
def test_case_origin_human_reference() -> None:
    cands = HO / "candidates.jsonl"
    if not cands.exists():
        pytest.skip("D3 首轮交接包尚未生成")
    for line in cands.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        co = rec["trace"]["case_origin"]
        assert co["kind"] == "human_reference_sample"
        assert co["author"] == "human_offline(S2)"
        assert co["is_model_generated_candidate"] is False
        assert co["stub_outputs_included"] is False
        assert co["real_generation_executed"] is False
        # 与原 trace.author 一致（人工编写）
        assert rec["trace"]["author"] == "human_offline(S2)"


# ⑧ 真实生成未执行：状态 pending + 两项原因在册（额度未批准、配置缺失）
def test_real_run_pending_with_reasons() -> None:
    s_path = HO / "summary.json"
    if not s_path.exists():
        pytest.skip("D3 首轮交接包尚未生成")
    s = json.loads(s_path.read_text(encoding="utf-8"))
    assert s["package_nature"] == "离线预审，真实生成未执行"
    st = s["real_run_status"]
    assert st["state"] == "pending"
    assert len(st["reasons"]) == 2
    assert "额度未批准" in st["reasons"][0] and "不自行推定授权" in st["reasons"][0]
    assert "配置缺失" in st["reasons"][1]
    assert "另建输出目录" in st["when_ready"] and "不覆盖" in st["when_ready"]
    readme = (HO / "README.md").read_text(encoding="utf-8")
    assert "离线预审，真实生成未执行" in readme
    assert "人工参考样例" in readme and "不是测试替身" in readme
