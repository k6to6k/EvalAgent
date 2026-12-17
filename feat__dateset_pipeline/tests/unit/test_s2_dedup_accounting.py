"""重复拦截与调用次数的统计口径回归（需求 87787）：零模型调用。

核心断言：重复拦截属"已调用后判重复"——Provider 调用已发生并计入
provider_calls/用量（不因拒收而归零）；与"调用前跳过"（max_calls，零调用）
分开统计。attempt_no 口径：重复=1（调用后），max_calls=0（调用前）。
"""

from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig
from openkb_eval.datasets.builder.s2_generate.generate import (
    GenerationPipeline,
    build_dedup_registry,
)
from openkb_eval.datasets.builder.s2_generate.provider import FakeMode, FakeProvider
from tests.unit.test_s2_generation import FIXED_TS, FPS, make_context, run_fake


def _budget() -> BudgetConfig:
    return BudgetConfig(
        context_window=10**6,
        max_output_tokens=128000,
        request_max_tokens=4096,
        chars_per_token=2.2,
        margin_ratio=0.1,
        output_limit_param="max_tokens",
    )


# ① 重复拦截 ≠ 零调用：调用数计入 provider_calls，duplicate_after_call 同步计数
def test_duplicate_after_call_accounted_as_real_call(tmp_path: Path) -> None:
    hist = tmp_path / "data/run_old"
    hist.mkdir(parents=True)
    (hist / "candidates.jsonl").write_text(
        json.dumps(
            {
                "case": {
                    "case_id": "QAD1-0009",
                    "question": "入职满五年的员工每年享受多少天年假？",
                    "paraphrases": ["司龄满五年不满十年的员工年假天数是多少？"],
                }
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    reg = build_dedup_registry(tmp_path / "data")

    class Dup:
        def __init__(self) -> None:
            self.call_count = 0

        def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
            self.call_count += 1
            return json.dumps(
                {
                    "status": "generated",
                    "question": "司龄满五年不满十年的员工年假天数是多少？",  # 命中历史改写
                    "paraphrases": ["无关改写"],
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

    provider = Dup()
    pipeline = GenerationPipeline(
        provider,
        batch_id="B-X",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="stub",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=_budget(),
        historical_dedup_registry=reg,
    )
    result = pipeline.run([make_context("SEED-000001", "a")])
    s = result.summary
    assert s.counts.duplicate == 1 and s.counts.duplicate_after_call == 1
    assert s.counts.accepted == 0
    assert provider.call_count == 1  # 真实发生了 1 次调用
    assert s.provider_calls == 1  # 计入调用统计，非零调用
    assert result.failures[0].attempt_no == 1  # 调用后判重复
    assert "已调用后判重复" in result.failures[0].message


# ② 批内重复同口径：调用后判重复，计入 duplicate_after_call
def test_intra_batch_duplicate_same_accounting(tmp_path: Path) -> None:
    result = run_fake(
        tmp_path,
        [make_context("SEED-000001", "a"), make_context("SEED-000002", "b")],
        mode=FakeMode.DUPLICATE,
    )
    assert result.summary.counts.duplicate >= 1
    assert result.summary.counts.duplicate_after_call == result.summary.counts.duplicate
    assert result.summary.provider_calls >= result.summary.counts.duplicate  # 重复对应真实调用


# ③ 调用前跳过（max_calls）才是零调用：attempt_no=0，不进 duplicate_after_call
def test_pre_call_skip_is_zero_call(tmp_path: Path) -> None:
    provider = FakeProvider(FakeMode.OK)
    pipeline = GenerationPipeline(
        provider,
        batch_id="B-Y",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="fake",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=_budget(),
        max_calls=1,
    )
    result = pipeline.run([make_context("SEED-000001", "a"), make_context("SEED-000002", "b")])
    assert result.summary.counts.skipped_max_calls == 1  # 调用前跳过
    assert result.summary.counts.duplicate_after_call == 0  # 与重复口径分离
    assert result.summary.provider_calls == 1  # 只有实际调用计入
    skip = [f for f in result.failures if f.code.value == "MAX_CALLS_REACHED"][0]
    assert skip.attempt_no == 0  # 调用前：attempt_no=0
