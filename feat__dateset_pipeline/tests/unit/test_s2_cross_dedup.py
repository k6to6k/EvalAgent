"""跨运行/跨批次精确去重回归（需求 87786）：零模型调用，纯替身。

覆盖：① 跨运行重复（新主问题=历史主问题）；② 主问题与改写交叉重复
（新主问题=历史改写 / 新改写=历史主问题）；③ 同批重复（批内键保持）；
④ 交付副本不重复计数（registry 中同一 case 副本只登记一次）；
⑤ 语义近重复不命中（精确口径边界）；⑥ 历史文件不被修改；
⑦ pipeline 集成：命中记录历史 case_id/run/原因且不消耗额外请求补题。
"""

from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig
from openkb_eval.datasets.builder.s2_generate.generate import (
    GenerationPipeline,
    build_dedup_registry,
    check_cross_run_duplicate,
)
from openkb_eval.datasets.builder.s2_generate.provider import FakeMode, FakeProvider
from tests.unit.test_s2_generation import FIXED_TS, FPS, make_context, run_fake


def _write_candidates(directory: Path, case_id: str, question: str, paras: list[str]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    line = json.dumps(
        {
            "case": {"case_id": case_id, "question": question, "paraphrases": paras},
            "trace": {"case_id": case_id},
        },
        ensure_ascii=False,
    )
    (directory / "candidates.jsonl").write_text(line + "\n", encoding="utf-8")


Q1 = "入职满五年的员工每年享受多少天年假？"
P1 = "司龄满五年不满十年的员工年假天数是多少？"
Q_NEW = "公司规定的差旅住宿费一线城市限额是每晚多少元？"


def _registry(tmp_path: Path) -> dict[str, set[str]]:
    return build_dedup_registry(tmp_path / "data")


def _mk_hist(tmp_path: Path) -> Path:
    d = tmp_path / "data/s2_integration/B-old/run_a"
    _write_candidates(d, "QAD1-0009", Q1, [P1])
    return d


# ① 跨运行重复：新主问题 = 历史主问题
def test_cross_run_question_duplicate(tmp_path: Path) -> None:
    _mk_hist(tmp_path)
    reg = _registry(tmp_path)
    hit = check_cross_run_duplicate(Q1, ["无关改写"], reg)
    assert hit is not None and hit["matched_case_ids"] == ["QAD1-0009"]
    assert hit["new_text_kind"] == "question"


# ② 交叉重复：新主问题 = 历史改写；新改写 = 历史主问题
def test_cross_kind_duplicates(tmp_path: Path) -> None:
    _mk_hist(tmp_path)
    reg = _registry(tmp_path)
    hit1 = check_cross_run_duplicate(P1, ["无关"], reg)  # 新主问题命中历史改写
    assert hit1 is not None and hit1["matched_case_ids"] == ["QAD1-0009"]
    hit2 = check_cross_run_duplicate("全新主问题", [Q1], reg)  # 新改写命中历史主问题
    assert hit2 is not None and hit2["new_text_kind"] == "paraphrase_1"


# ③ 同批重复（批内键保持，pipeline 层既有行为不回归）
def test_intra_batch_duplicate_still_works(tmp_path: Path) -> None:
    result = run_fake(
        tmp_path,
        [make_context("SEED-000001", "a"), make_context("SEED-000002", "b")],
        mode=FakeMode.DUPLICATE,
    )
    assert result.summary.counts.accepted == 1
    assert result.summary.counts.duplicate >= 1


# ④ 交付副本不重复计数：同一条目在归档目录为字节副本 → 键登记不膨胀
def test_delivery_copy_not_double_counted(tmp_path: Path) -> None:
    d = _mk_hist(tmp_path)
    archive = tmp_path / "data/s3_handover/pkg"
    archive.mkdir(parents=True)
    (archive / "candidates.jsonl").write_bytes((d / "candidates.jsonl").read_bytes())
    reg = _registry(tmp_path)
    key = Q1.casefold()
    assert key in reg and reg[key] == {"QAD1-0009"}  # 仍只有一个 case_id


# ⑤ 语义近重复不命中（精确口径边界：非精确文本不拦截，仍属未实现）
def test_semantic_near_duplicate_not_caught(tmp_path: Path) -> None:
    _mk_hist(tmp_path)
    reg = _registry(tmp_path)
    assert check_cross_run_duplicate("工作满五年的员工每年年假几天？", ["无关"], reg) is None


# ⑥ 历史文件不被修改（登记为纯读扫描）
def test_history_files_unchanged(tmp_path: Path) -> None:
    d = _mk_hist(tmp_path)
    before = (d / "candidates.jsonl").read_bytes()
    _registry(tmp_path)
    assert (d / "candidates.jsonl").read_bytes() == before


# ⑦ pipeline 集成：命中 → EXACT_DUPLICATE 记录历史 case_id 与原因，零补题
def test_pipeline_blocks_cross_run_duplicate(tmp_path: Path) -> None:
    _mk_hist(tmp_path)  # 历史：QAD1-0009 = Q1/P1
    reg = _registry(tmp_path)

    class HistEcho:
        """替身：返回主问题与历史改写 P1 完全一致（触发跨运行命中）。"""

        def __init__(self) -> None:
            self.call_count = 0

        def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
            self.call_count += 1
            return json.dumps(
                {
                    "status": "generated",
                    "question": P1,  # 与历史 QAD1-0009 的改写逐字一致
                    "paraphrases": ["另一个无关改写"],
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

    provider = HistEcho()
    pipeline = GenerationPipeline(
        provider,
        batch_id="B-NEW",
        output_dir=tmp_path / "run_new",
        input_fingerprints=FPS,
        model_name="stub",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=BudgetConfig(
            context_window=10**6,
            max_output_tokens=128000,
            request_max_tokens=4096,
            chars_per_token=2.2,
            margin_ratio=0.1,
            output_limit_param="max_tokens",
        ),
        historical_dedup_registry=reg,
    )
    result = pipeline.run([make_context("SEED-000001", "a")])
    assert result.summary.counts.accepted == 0
    assert result.summary.counts.duplicate == 1
    assert provider.call_count == 1  # 无补题：命中后不再发起第二次请求
    dup = result.failures[0]
    assert dup.code.value == "EXACT_DUPLICATE"
    assert "QAD1-0009" in dup.message and "跨运行精确重复" in dup.message
    assert "run-" in dup.message  # 记录本运行标识


# ⑧ 非重复候选正常通过（历史登记不误伤全新题面）
def test_pipeline_allows_novel_question(tmp_path: Path) -> None:
    _mk_hist(tmp_path)
    reg = _registry(tmp_path)
    provider = FakeProvider(FakeMode.OK)
    pipeline = GenerationPipeline(
        provider,
        batch_id="B-NEW",
        output_dir=tmp_path / "run_new",
        input_fingerprints=FPS,
        model_name="fake",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=BudgetConfig(
            context_window=10**6,
            max_output_tokens=128000,
            request_max_tokens=4096,
            chars_per_token=2.2,
            margin_ratio=0.1,
            output_limit_param="max_tokens",
        ),
        historical_dedup_registry=reg,
    )
    result = pipeline.run([make_context("SEED-000001", "a")])
    assert result.summary.counts.accepted == 1  # FakeProvider 题面与历史不同 → 放行
