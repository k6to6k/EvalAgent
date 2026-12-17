"""QA-D1 答案要点草案测试（接口 v1，需求 84450《S2→S3 首轮诊断交接接口 v1》）。

覆盖：v1 纯对象格式落盘与 sha256、加载校验（顶层对象/键 case_id/值非空字符串数组）、
1:1 一致性（遗漏/孤立/空值）、生成运行端到端（元数据入 summary 不入 facts 顶层）、
FACTS_BROKEN 拒收、重复候选无孤立。不实现/不修改 S3 验证逻辑。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.facts import (
    FACTS_FILENAME,
    FACTS_INTERFACE_VERSION,
    FACTS_REVIEW_STATUS,
    FACTS_SOURCE,
    AnswerPoint,
    CaseFacts,
    check_facts_consistency,
    load_facts_file,
    render_facts_mapping,
)
from openkb_eval.datasets.builder.s2_generate.parsing import ParseFailure, parse_provider_output
from openkb_eval.datasets.builder.s2_generate.prompts import render_qa_d1_prompt
from openkb_eval.datasets.builder.s2_generate.provider import FakeMode, FakeProvider
from tests.unit.test_s2_generation import make_context, run_fake


def _facts(n: int = 2) -> list[CaseFacts]:
    return [
        CaseFacts(
            case_id=f"QAD1-000{i}",
            answer_points=[
                AnswerPoint(
                    point=f"第{i}条候选的事实要点甲：条件与数值完整。", doc_id="doc-a", span="s"
                ),
                AnswerPoint(
                    point=f"第{i}条候选的事实要点乙：含否定词与时间限定。", doc_id="doc-a", span="s"
                ),
            ],
        )
        for i in range(1, n + 1)
    ]


# ---------------------------------------------------------------------------
# 接口 v1：文件格式与加载校验
# ---------------------------------------------------------------------------


def test_facts_file_is_plain_mapping_with_sha256(tmp_path: Path) -> None:

    _, sha = __import__(
        "openkb_eval.datasets.builder.s2_generate.facts", fromlist=["write_facts_file"]
    ).write_facts_file(_facts(2), tmp_path)
    raw = (tmp_path / FACTS_FILENAME).read_text(encoding="utf-8")
    payload = json.loads(raw)
    # 单个 JSON 对象（非 JSONL）；顶层只有 case_id 键，不混元数据
    assert set(payload) == {"QAD1-0001", "QAD1-0002"}
    assert all(
        isinstance(v, list) and v and all(isinstance(x, str) for x in v) for v in payload.values()
    )
    assert not raw.lstrip().startswith('{"schema_version')  # 顶层无元数据
    assert sha == hashlib.sha256((tmp_path / FACTS_FILENAME).read_bytes()).hexdigest()
    assert load_facts_file(tmp_path / FACTS_FILENAME) == payload


def test_load_facts_rejects_bad_shapes(tmp_path: Path) -> None:
    import pytest

    bad_samples = [
        json.dumps([{"case_id": "QAD1-0001", "points": ["x"]}]),  # 顶层是数组
        json.dumps({"QAD1-0001": []}),  # 空数组
        json.dumps({"QAD1-0001": ["ok", 123]}),  # 含非字符串
        json.dumps({"QAD1-0001": ["  "]}),  # 空白串
        json.dumps({"": ["x"]}),  # 空 case_id 键
    ]
    for i, bad in enumerate(bad_samples):
        p = tmp_path / f"bad{i}.json"
        p.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            load_facts_file(p)


def test_consistency_checker_interface_v1() -> None:
    mapping = render_facts_mapping(_facts(2))
    ok = check_facts_consistency(["QAD1-0001", "QAD1-0002"], mapping)
    assert ok["one_to_one"] is True and ok["empty_fact_values"] == []
    miss = check_facts_consistency(["QAD1-0001", "QAD1-0002", "QAD1-0003"], mapping)
    assert miss["one_to_one"] is False and miss["missing_in_facts"] == ["QAD1-0003"]
    orphan = check_facts_consistency(["QAD1-0001"], mapping)
    assert orphan["one_to_one"] is False and orphan["orphan_facts"] == ["QAD1-0002"]


# ---------------------------------------------------------------------------
# 生成运行端到端：元数据入 summary（含 sha256），facts 顶层纯对象
# ---------------------------------------------------------------------------


def test_run_writes_v1_facts_and_summary_metadata(tmp_path: Path) -> None:
    out_dir = tmp_path / "run"
    result = run_fake(
        tmp_path, [make_context("SEED-000001", "a"), make_context("SEED-000002", "b")]
    )
    mapping = load_facts_file(out_dir / FACTS_FILENAME)
    assert set(mapping) == {case.case_id for case in result.cases}  # 键集合=入选候选
    summary = json.loads((out_dir / "generation_summary.json").read_text(encoding="utf-8"))
    meta = summary["verification_facts"]
    assert meta["schema_version"] == FACTS_INTERFACE_VERSION
    assert meta["source"] == FACTS_SOURCE
    assert meta["review_status"] == FACTS_REVIEW_STATUS
    assert meta["sha256"] == hashlib.sha256((out_dir / FACTS_FILENAME).read_bytes()).hexdigest()
    assert meta["consistency"]["one_to_one"] is True
    # 接口 v1【4】：接口字段
    assert summary["evidence_scope"] == "seed_chunks"  # 默认仅 chunk
    # trace 不重复存储要点（AnswerPoint 不出现在 trace 字段中）
    for line in (out_dir / "candidates.jsonl").read_text(encoding="utf-8").splitlines():
        trace = json.loads(line)["trace"]
        assert "answer_points" not in trace and "verification" not in trace


def test_run_custom_corpus_kind_and_quotas(tmp_path: Path) -> None:
    from openkb_eval.datasets.builder.s2_generate.generate import GenerationPipeline
    from openkb_eval.datasets.builder.s2_generate.provider import FakeProvider
    from tests.unit.test_s2_generation import FIXED_TS, FPS

    pipeline = GenerationPipeline(
        FakeProvider(),
        batch_id="B-TEST",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="fake-provider",
        checked_at=FIXED_TS,
        run_mode="fake_provider",
        corpus_kind="synthetic",
        quotas={
            "s2_generation": {"max_model_calls": 3},
            "s3_verification": {"max_model_calls": None},
        },
    )
    pipeline.run([make_context("SEED-000001", "a")])
    summary = json.loads((tmp_path / "run/generation_summary.json").read_text(encoding="utf-8"))
    assert summary["corpus_kind"] == "synthetic"
    assert summary["quotas"]["s2_generation"]["max_model_calls"] == 3
    assert summary["quotas"]["s3_verification"]["max_model_calls"] is None  # 未定不编造
    assert summary["provider"]["version"] is None  # 未知版本不编造（FakeProvider 无版本场景）


def test_facts_broken_rejected_no_orphan(tmp_path: Path) -> None:
    out_dir = tmp_path / "run"
    result = run_fake(
        tmp_path,
        [make_context("SEED-000001", "a"), make_context("SEED-000002", "b")],
        mode=FakeMode.FACTS_BROKEN,
    )
    assert result.cases == [] and result.facts == []
    mapping = load_facts_file(out_dir / FACTS_FILENAME)
    assert mapping == {}  # 空对象（无候选→无键），仍是合法 v1 文件
    summary = json.loads((out_dir / "generation_summary.json").read_text(encoding="utf-8"))
    assert summary["verification_facts"]["entries"] == 0
    assert summary["verification_facts"]["consistency"]["one_to_one"] is True


def test_duplicate_candidate_no_fact_entry(tmp_path: Path) -> None:
    result = run_fake(
        tmp_path,
        [make_context("SEED-000001", "a"), make_context("SEED-000002", "b")],
        mode=FakeMode.DUPLICATE,
    )
    assert result.summary.counts.accepted == 1 and len(result.facts) == 1
    mapping = load_facts_file(tmp_path / "run" / FACTS_FILENAME)
    assert check_facts_consistency([c.case_id for c in result.cases], mapping)["one_to_one"] is True


# ---------------------------------------------------------------------------
# 生成期证据依据校验（不变量，随接口 v1 保留）
# ---------------------------------------------------------------------------


def test_parse_answer_points_required_and_grounded() -> None:
    provider = FakeProvider()
    raw = provider.complete(
        render_qa_d1_prompt(make_context("SEED-000001", "a")), model="m", temperature=0.0, seed=1
    )
    parsed = parse_provider_output(raw)
    assert parsed is not None and parsed.status == "generated"
    assert parsed.answer_points and all(p.doc_id == "doc-a" for p in parsed.answer_points)
    payload = json.loads(raw)
    payload.pop("answer_points")
    result = parse_provider_output(json.dumps(payload, ensure_ascii=False))
    assert isinstance(result, ParseFailure) and "answer_points" in result.message
