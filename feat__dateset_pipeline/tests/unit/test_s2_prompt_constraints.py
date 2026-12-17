"""出题模板口径约束回归（需求 86644）：零模型调用，全部替身。

两类检查**明确区分，不得互相替代**：
A. 模板约束检查（静态）：渲染后的 Prompt 必须包含规则 8 的口径保留约束——
   同义改写保留主体/范围/条件/时间口径；"本公司司龄"不得泛化为"累计工龄"；
   原文未规定情形（如司龄不足一年）不得补造。
B. 真实生成效果验证（边界声明）：当前管线**没有**改写语义校验——违规改写
   （司龄→累计工龄）不会被 S2 拦截；效果取决于模型遵循 Prompt 与 S3 侧检查，
   只能由真实运行验证（本轮零模型调用，未验证，不宣称有效）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig
from openkb_eval.datasets.builder.s2_generate.generate import GenerationPipeline
from openkb_eval.datasets.builder.s2_generate.prompts import (
    PROMPT_TEMPLATE_ID,
    PROMPT_TEMPLATE_VERSION,
    render_qa_d1_prompt,
)
from openkb_eval.datasets.builder.s2_generate.provider import FakeMode, FakeProvider
from tests.unit.test_s2_generation import FIXED_TS, FPS, make_context

REPO = Path(__file__).resolve().parents[2]
RUN3_SUMMARY = (
    REPO / "data/s2_integration/B-2026-11-02/generation_run3_20261103/generation_summary.json"
)


def _budget() -> BudgetConfig:
    return BudgetConfig(
        context_window=10**6,
        max_output_tokens=128000,
        request_max_tokens=4096,
        chars_per_token=2.2,
        margin_ratio=0.1,
        output_limit_param="max_tokens",
    )


def _flat(prompt: str) -> str:
    """折叠全部空白，规避模板换行/缩进对子串断言的干扰。"""
    return re.sub(r"\s+", "", prompt)


# ---------------------------------------------------------------------------
# A. 模板约束检查（静态；通过 ≠ 生成效果已验证）
# ---------------------------------------------------------------------------


def test_template_version_bumped() -> None:
    assert PROMPT_TEMPLATE_ID == "qa_d1_question_gen"
    assert PROMPT_TEMPLATE_VERSION == "0.8.0"
    prompt = render_qa_d1_prompt(make_context("SEED-000001", "a"))
    assert "1-4 条" in prompt
    assert "直接保留一条完整原句" in prompt
    assert "不单列无主体的通用期限" in prompt


def test_prompt_contains_paraphrase_scope_constraints() -> None:
    prompt = _flat(render_qa_d1_prompt(make_context("SEED-000001", "a")))
    # 规则 8 全部口径要素（空白折叠后匹配）
    assert "同义改写必须保留原问题的主体、范围、条件和时间口径" in prompt
    assert "不得扩大、缩小或替换任何限定" in prompt
    # 年假材料口径：不得泛化 + 不得补造
    assert "本公司司龄" in prompt and "在本公司入职年限" in prompt
    assert "累计工龄" in prompt and "总工龄" in prompt  # 以禁止性示例出现
    assert "不足一年" in prompt and "不得在题面或改写中补造规则" in prompt
    # paraphrases 字段说明挂接规则 8
    assert "硬性规则8的口径保留要求" in prompt


def test_prompt_contains_111070_point_constraints() -> None:
    """111070：规则 9-12（S3 第一/二批退回反馈的出题约束）。"""
    prompt = _flat(render_qa_d1_prompt(make_context("SEED-000001", "a")))
    # 规则 9：要点贴合证据原文，保留否定/例外/条件/数值单位
    assert "答案要点贴合证据原文" in prompt
    assert "否定与例外" in prompt and "数值与单位必须原样保留" in prompt
    assert "不要拆成脱离主语或对象的孤立短句" in prompt
    # 规则 10：要点只答所问（不加未问的目的/日期/背景）
    assert "要点只答所问" in prompt
    assert "制定目的" in prompt and "不得写入要点" in prompt
    # 规则 11：枚举拆分与不重复、不缺主语
    assert "枚举拆分与不重复" in prompt
    assert "不得输出两条内容重复的要点" in prompt
    # 规则 12：证据不足收窄或拒出
    assert "证据不足收窄或拒出" in prompt
    assert "不得靠改写题面或要点掩盖证据缺口" in prompt


def test_constraint_version_reaches_summary(tmp_path: Path) -> None:
    pipeline = GenerationPipeline(
        FakeProvider(FakeMode.OK),
        batch_id="B-TEMPLATE",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="fake",
        run_mode="fake_provider",
        checked_at=FIXED_TS,
    )
    result = pipeline.run([make_context("SEED-000001", "a")])
    assert result.summary.template == {
        "id": PROMPT_TEMPLATE_ID, "version": PROMPT_TEMPLATE_VERSION}


# ---------------------------------------------------------------------------
# B. 真实生成效果验证（边界声明；本轮零模型调用，效果未验证）
# ---------------------------------------------------------------------------


class _TenureGeneralizingStub:
    """替身：返回把"本公司司龄"泛化为"累计工龄"的违规改写。"""

    def __init__(self) -> None:
        self.last_call_report: dict[str, object] | None = None

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
        self.last_call_report = {
            "model_configured": model,
            "model_reported": "stub",
            "usage": None,
            "latency_ms": 1,
        }
        return json.dumps(
            {
                "status": "generated",
                "question": "在本公司入职满五年的员工每年享受多少天年假？",
                "paraphrases": [
                    "累计工龄满五年的员工每年能休几天年假？",
                    "总工龄五年可休几天年假？",
                ],
                "evidence": [
                    {
                        "doc_id": "doc-a",
                        "span": "annual leave rule a grants 10 days after five years",
                        "grade": 3,
                    }
                ],
                "difficulty": "easy",
                "answer_points": [
                    {
                        "point": "10 天",
                        "doc_id": "doc-a",
                        "span": "annual leave rule a grants 10 days after five years",
                    }
                ],
            },
            ensure_ascii=False,
        )


def test_pipeline_does_not_semantically_validate_paraphrases(tmp_path: Path) -> None:
    """边界声明：S2 现无改写语义校验——违规改写（司龄→累计工龄）会被接受。

    本测试固化该边界：约束的执行依赖 (1) 模型遵循 Prompt 规则 8；(2) S3 侧
    NLI/反向验证。**模板静态检查（A 类）通过不等于生成效果已验证**；效果
    验证需真实运行（本轮零模型调用，未执行）。若未来加入语义校验导致本测试
    失败，属预期演进——届时应同步提供效果验证新回归。
    """
    pipeline = GenerationPipeline(
        _TenureGeneralizingStub(),
        batch_id="B-EFFECT-BOUNDARY",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="stub",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=_budget(),
    )
    result = pipeline.run([make_context("SEED-000001", "a")])
    assert result.summary.counts.accepted == 1  # 违规改写未被拦截（如实登记边界）
    case = json.loads((tmp_path / "run/candidates.jsonl").read_text(encoding="utf-8"))["case"]
    assert any("累计工龄" in p or "总工龄" in p for p in case["paraphrases"])


def test_historical_run3_predates_rule8() -> None:
    """历史隔离：run3 由 v0.4.0 模板生成，不含规则 8——历史产物不改写。"""
    if not RUN3_SUMMARY.exists():
        pytest.skip("run3 产物不在本检出内（如源码包独立运行）")
    summary = json.loads(RUN3_SUMMARY.read_text(encoding="utf-8"))
    assert summary["template"]["version"] == "0.4.0"
    assert summary["template"]["version"] != PROMPT_TEMPLATE_VERSION  # 新规则不影响历史判定
