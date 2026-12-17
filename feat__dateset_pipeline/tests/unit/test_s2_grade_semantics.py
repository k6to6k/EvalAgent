"""grade 语义代表性回归样例（需求 84537，S3 反馈 QAD1-0011 误标）。

样例语义（对齐 Prompt v0.5.0 硬性规则 0；0.5.0 新增规则 8 见 test_s2_prompt_constraints.py）：
- 直接答案文档 → grade=3（含其他无关流程不影响判 3）；
- 必要配套证据 → grade=2（前提/分档规则，不含直接答案）；
- 无关文档 → 不进入 evidence（gold 只收 grade≥2 的相关文档）。

不引入「多文档全 3 拒收」（已按 83879 取消）；不把所有文档统一硬改为 3。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from openkb_eval.datasets.builder.s2_generate.generate import aggregate_document_grades
from openkb_eval.datasets.builder.s2_generate.models import CandidateCase, GoldSpan, RelevanceGrade
from openkb_eval.datasets.builder.s2_generate.parsing import EvidenceDraft
from openkb_eval.datasets.builder.s2_generate.prompts import (
    render_qa_d1_prompt,
)


def _case(gold_spans, grades, **over):
    payload = {
        "case_id": "QAD1-0001",
        "dataset_id": "QA-D1",
        "question": "入职满三年不满五年的员工每年几天年假？",
        "paraphrases": ["司龄三年到五年的年假天数？", "满三年不满五年年假几天？"],
        "gold_doc_ids": [g.doc_id for g in grades],
        "gold_spans": gold_spans,
        "relevance_grades": grades,
        "scenario": "same_domain",
        "difficulty": "easy",
        "source": "synthetic",
    }
    payload.update(over)
    return CandidateCase.model_validate(payload)


# ---------------------------------------------------------------------------
# 样例 1：直接答案文档（含无关流程条款）→ 应为 3，不因文档含其他内容降为 2
# ---------------------------------------------------------------------------


def test_direct_answer_doc_with_unrelated_clauses_is_grade3() -> None:
    """年假文档同时含加班/离职条款，但 span 直接给出答案 → 合法判 3。"""
    case = _case(
        [GoldSpan(doc_id="annual-leave", span="入职满三年不满五年的员工，每年享受年假七天。")],
        [RelevanceGrade(doc_id="annual-leave", grade=3)],
    )
    assert case.relevance_grades[0].grade == 3


def test_misgraded_direct_answer_as_2_is_allowed_by_schema_but_flagged_by_prompt() -> None:
    """schema 层 grade=2 合法（枚举 {2,3}），误标属语义错误而非结构错误——
    由 Prompt 判定标准约束模型输出，S2 不做硬性改写（不统一改 3）。"""
    case = _case(
        [GoldSpan(doc_id="annual-leave", span="员工年假天数按司龄分档确定。")],
        [RelevanceGrade(doc_id="annual-leave", grade=2)],
    )
    assert case.relevance_grades[0].grade == 2  # 结构合法；语义修正依赖 prompt


# ---------------------------------------------------------------------------
# 样例 2：必要配套证据 → 2（前提/分档规则本身不含问题答案）
# ---------------------------------------------------------------------------


def test_necessary_supporting_evidence_is_grade2() -> None:
    """分档规则文档是回答前提但不含答案 → 判 2 合法。"""
    case = _case(
        [GoldSpan(doc_id="leave-policy", span="年假天数按司龄分档，档位由入职年限确定。")],
        [RelevanceGrade(doc_id="leave-policy", grade=2)],
    )
    assert case.relevance_grades[0].grade == 2


# ---------------------------------------------------------------------------
# 样例 3：混合分级（直接答案 3 + 配套 2）——独立评级，不统一同一值
# ---------------------------------------------------------------------------


def test_mixed_grading_independent_per_doc() -> None:
    case = _case(
        [
            GoldSpan(doc_id="annual-leave", span="满三年不满五年年假七天。"),
            GoldSpan(doc_id="leave-policy", span="年假按司龄分档确定。"),
        ],
        [
            RelevanceGrade(doc_id="annual-leave", grade=3),
            RelevanceGrade(doc_id="leave-policy", grade=2),
        ],
    )
    assert [g.grade for g in case.relevance_grades] == [3, 2]


def test_all_grade3_with_basis_still_allowed() -> None:
    """两篇均直接含答案 → 全 3 合法（未恢复“多文档全 3 拒收”，83879 已取消）。"""
    _case(
        [GoldSpan(doc_id="a", span="答案一。"), GoldSpan(doc_id="b", span="答案二。")],
        [RelevanceGrade(doc_id="a", grade=3), RelevanceGrade(doc_id="b", grade=3)],
    )


# ---------------------------------------------------------------------------
# 样例 4：无关文档不得进入 gold（枚举外 grade 与越界 grade 拒收）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("grade", [0, 1, 4])
def test_out_of_range_grade_rejected(grade: int) -> None:
    with pytest.raises(ValidationError):
        _case([GoldSpan(doc_id="d", span="s")], [RelevanceGrade(doc_id="d", grade=grade)])


def test_unrelated_doc_not_in_gold_by_construction() -> None:
    """无关文档（不含答案也不构成前提）不进入 evidence/gold——由 Prompt 要求与
    S3 验证把关；schema 侧表现为 gold 非空且每篇 grade∈{2,3}。"""
    case = _case(
        [GoldSpan(doc_id="related", span="相关内容。")],
        [RelevanceGrade(doc_id="related", grade=2)],
    )
    assert "unrelated-doc" not in case.gold_doc_ids


# ---------------------------------------------------------------------------
# Prompt 判定标准在模板中生效（版本断言移至 test_s2_prompt_constraints.py）
# ---------------------------------------------------------------------------


def test_prompt_contains_grade_criteria() -> None:
    from tests.unit.test_s2_generation import make_context

    prompt = render_qa_d1_prompt(make_context("SEED-000001", "a"))
    assert "grade=3 表示" in prompt and "直接支持当前问题的答案" in prompt
    assert "grade=2 表示" in prompt and "配套证据" in prompt
    assert "不影响其作为直接证据判为 3" in prompt
    assert "独立评级" in prompt  # 不统一标同一值


# ---------------------------------------------------------------------------
# 需求 84539：片段级证据 → 文档级评级聚合
# ---------------------------------------------------------------------------


def _ev(doc: str, grade: int, span: str = "片段。") -> EvidenceDraft:
    return EvidenceDraft(doc_id=doc, span=span, grade=grade)


def test_aggregate_same_doc_2_then_3_equals_3_then_2() -> None:
    """同 doc 先2后3、先3后2 → 聚合结果一致（=3，顺序无关）。"""
    a = aggregate_document_grades([_ev("d", 2), _ev("d", 3)])
    b = aggregate_document_grades([_ev("d", 3), _ev("d", 2)])
    assert [(g.doc_id, g.grade) for g in a] == [("d", 3)]
    assert [(g.doc_id, g.grade) for g in b] == [("d", 3)]


def test_aggregate_all_2_stays_2() -> None:
    """同 doc 全 2 → 文档级 2（不无条件改 3）。"""
    result = aggregate_document_grades([_ev("d", 2), _ev("d", 2)])
    assert [(g.doc_id, g.grade) for g in result] == [("d", 2)]


def test_aggregate_multi_doc_independent() -> None:
    """不同 doc 各自独立聚合，保持首现顺序。"""
    result = aggregate_document_grades([_ev("b", 2), _ev("a", 3), _ev("b", 3), _ev("a", 2)])
    assert [(g.doc_id, g.grade) for g in result] == [("b", 3), ("a", 3)]


def test_case_rejects_duplicate_doc_grades() -> None:
    """文档级唯一性校验：同 doc 两条 grades（未聚合）→ 拒收。"""
    with pytest.raises(ValidationError, match="文档级评级"):
        _case(
            [GoldSpan(doc_id="d", span="配套。")],
            [RelevanceGrade(doc_id="d", grade=2), RelevanceGrade(doc_id="d", grade=3)],
            gold_doc_ids=["d"],  # 单篇 gold + 两条同 doc 评级 → 命中文档级唯一校验
        )


def test_end_to_end_multi_evidence_same_doc_aggregates(tmp_path: Path) -> None:
    """端到端：模型同 doc 两条 evidence（2 配套 + 3 答案）→ case 单条 grade=3，
    gold_spans 保留两条片段（直接答案不遗漏）。"""
    import json as _json

    from openkb_eval.datasets.builder.s2_generate.generate import GenerationPipeline
    from openkb_eval.datasets.builder.s2_generate.provider import _generation_payload
    from tests.unit.test_s2_generation import FIXED_TS, FPS, make_context

    class MultiEvidenceProvider:
        def __init__(self) -> None:
            self.last_call_report = None

        def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
            ctx_text = "annual leave rule a grants 10 days after five years"
            payload = _generation_payload(
                question="满三年不满五年年假几天？（测试）",
                doc_id="doc-a",
                span=ctx_text[:20],
                grade=3,
                extra_evidence=[{"doc_id": "doc-a", "span": ctx_text[20:], "grade": 2}],
            )
            return _json.dumps(payload, ensure_ascii=False)

    pipeline = GenerationPipeline(
        MultiEvidenceProvider(),
        batch_id="B-TEST",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="multi",
        checked_at=FIXED_TS,
        run_mode="fake_provider",
        budget_allow_no_budget=True,  # 非 FakeProvider 替身：受控例外显式开启
    )
    result = pipeline.run([make_context("SEED-000001", "a")])
    case = result.cases[0]
    assert len(case.relevance_grades) == 1
    assert case.relevance_grades[0].grade == 3  # max(3,2)，文档级聚合
    assert case.gold_doc_ids == ["doc-a"]
    assert len(case.gold_spans) == 2  # 两条片段均保留，直接答案未遗漏
