"""QA-D1 候选生成闭环测试（FakeProvider，不调用真实模型）。

覆盖：成功出题、明确无法生成、非法 JSON、校验失败（引用非法）、
批内精确去重、代码受控字段注入、编号/重跑防护与未决项声明。
所有 FakeProvider 产物均为测试产出（is_test_output=true）。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.generate import (
    CANDIDATES_FILENAME,
    FAILURES_FILENAME,
    SUMMARY_FILENAME,
    GenerationPipeline,
    build_fake_pipeline,
    load_existing_case_ids,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import SeedContext
from openkb_eval.datasets.builder.s2_generate.prompts import (
    render_qa_d1_prompt,
)
from openkb_eval.datasets.builder.s2_generate.provider import (
    FakeMode,
    FakeProvider,
    ProviderAuthError,
)
from openkb_eval.datasets.builder.s2_generate.s1_contract import (
    S1ChunkRecord,
    S1ProvenanceRecord,
    S1SeedRecord,
    Track,
)

FIXED_TS = datetime(2026, 10, 29, 12, 0, 0)
FPS = {"seed_queue.jsonl": "f" * 64, "corpus.jsonl": "e" * 64}


def make_provenance() -> S1ProvenanceRecord:
    return S1ProvenanceRecord(
        kind="authorized_snapshot",
        source_url="synthetic://authorized/1",
        license="INTERNAL",
        license_verified=True,
        snapshot_at=FIXED_TS,
        authorization_ref="SYNTHETIC-DEMO-ONLY",
        classification="synthetic",
        content_sha256="a" * 64,
    )


def make_chunk(chunk_id: str, doc_id: str, text: str) -> S1ChunkRecord:
    return S1ChunkRecord(
        chunk_id=chunk_id,
        doc_id=doc_id,
        text=text,
        domain="synthetic",
        lang="en",
        track=Track.PRIVATE,
        scenario="same_domain",
        target_datasets=["QA-D1"],
        entity_list=["rule"],
        quality_score=1.0,
        provenance=make_provenance(),
        token_start=0,
        token_end=16,
        token_len=16,
        content_sha256="b" * 64,
        text_sha256="c" * 64,
    )


def make_context(seed_id: str, tag: str) -> SeedContext:
    return SeedContext(
        seed=S1SeedRecord(
            seed_id=seed_id,
            chunk_ids=[f"doc-{tag}#c1"],
            domain="synthetic",
            track=Track.PRIVATE,
            target_datasets=["QA-D1"],
            scenario="same_domain",
            quality_score=1.0,
            sampled_at=FIXED_TS,
        ),
        chunks=[
            make_chunk(
                f"doc-{tag}#c1",
                f"doc-{tag}",
                f"annual leave rule {tag} grants 10 days after five years",
            )
        ],
        doc_ids=[f"doc-{tag}"],
    )


def run_fake(
    tmp_path: Path,
    contexts: list[SeedContext],
    mode: FakeMode | None = FakeMode.OK,
    existing: list[str] | None = None,
    subdir: str = "run",
) -> object:
    pipeline = build_fake_pipeline(
        batch_id="B-TEST",
        output_dir=tmp_path / subdir,
        input_fingerprints=FPS,
        mode=mode,
        existing_case_ids=existing or [],
        checked_at=FIXED_TS,
    )
    return pipeline.run(contexts)


# ---------------------------------------------------------------------------
# 成功路径与代码受控字段
# ---------------------------------------------------------------------------


def test_fake_provider_success_flow(tmp_path: Path) -> None:
    contexts = [make_context("SEED-000001", "a"), make_context("SEED-000002", "b")]
    result = run_fake(tmp_path, contexts)
    assert result.summary.counts.accepted == 2
    assert result.summary.counts.seeds_attempted == 2
    assert [case.case_id for case in result.cases] == ["QAD1-0001", "QAD1-0002"]
    assert result.summary.is_test_output is True
    assert result.summary.run_mode == "fake_provider"
    # 代码受控字段：模型输出不含、由编排注入
    for case in result.cases:
        assert case.dataset_id == "QA-D1"
        assert case.source == "synthetic"
        assert case.evaluation_k == 5
        assert case.scenario == "same_domain"  # S1 原值保留，未做中文映射
    # 溯源齐备：模板/模型/参数/时间/尝试记录/prompt 指纹
    for trace in result.traces:
        assert trace.template_id == "qa_d1_question_gen"
        assert trace.model_name == "fake-provider"
        assert trace.model_params == {"temperature": 0.0, "seed": 20261029}
        assert trace.generated_at == FIXED_TS
        assert [a.model_dump() for a in trace.attempts] == [
            {"attempt_no": 1, "outcome": "accepted", "code": None, "note": None}
        ]
        assert trace.prompt_fingerprint is not None
    assert result.summary.input_fingerprints == FPS


def test_output_files_written(tmp_path: Path) -> None:
    out_dir = tmp_path / "run"
    run_fake(tmp_path, [make_context("SEED-000001", "a")])
    lines = (out_dir / CANDIDATES_FILENAME).read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["case"]["case_id"] == "QAD1-0001"
    assert record["trace"]["seed_id"] == "SEED-000001"
    assert (out_dir / FAILURES_FILENAME).read_text(encoding="utf-8") == ""
    summary = json.loads((out_dir / SUMMARY_FILENAME).read_text(encoding="utf-8"))
    assert summary["counts"]["accepted"] == 1
    assert summary["is_test_output"] is True


def test_prompt_uses_only_input_evidence_and_no_code_fields(tmp_path: Path) -> None:
    context = make_context("SEED-000001", "a")
    prompt = render_qa_d1_prompt(context)
    assert "doc_id=doc-a" in prompt
    assert "annual leave rule a grants 10 days" in prompt
    # 模型不得决定编号/来源：Prompt 明确告知不输出这些字段
    assert "case_id" in prompt and "dataset_id" in prompt
    assert "由系统负责" in prompt
    # 需求 83952【4】：题面独立可理解（不依赖内部 doc_id）；span 为完整语义片段
    assert "独立可理解" in prompt
    assert "完整语义片段" in prompt
    assert "禁止机械截取开头前 N 个字符" in prompt


def test_fake_question_independent_of_doc_id(tmp_path: Path) -> None:
    result = run_fake(tmp_path, [make_context("SEED-000001", "a")])
    question = result.cases[0].question
    assert "doc-a" not in question and "doc-" not in question  # 不含内部标识
    span = result.cases[0].gold_spans[0].span
    assert span.endswith("years")  # 完整句子（非机械前 N 字符截断）
    assert span in make_context("SEED-000001", "a").doc_texts["doc-a"]


# ---------------------------------------------------------------------------
# 调用上限 / Provider 异常 / 调用留痕（需求 83952【3】）
# ---------------------------------------------------------------------------


class RaisingProvider:
    """调用即抛异常的替身，验证 PROVIDER_ERROR 不中断批次、不静默降级。"""

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
        raise ConnectionError("endpoint unreachable (test)")


def test_provider_error_recorded_not_degrading(tmp_path: Path) -> None:
    pipeline = GenerationPipeline(
        RaisingProvider(),
        batch_id="B-TEST",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="raising",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_allow_no_budget=True,  # 测试替身场景：受控例外显式开启
    )
    result = pipeline.run([make_context("SEED-000001", "a"), make_context("SEED-000002", "b")])
    assert result.summary.counts.seeds_attempted == 2
    assert result.cases == []
    codes = [f.code.value for f in result.failures]
    assert codes == ["PROVIDER_ERROR", "PROVIDER_ERROR"]  # 逐条记录，不中断批次
    assert all("ConnectionError" in f.message for f in result.failures)


def test_max_calls_hard_limit(tmp_path: Path) -> None:
    contexts = [make_context("SEED-000001", "a"), make_context("SEED-000002", "b")]
    pipeline = build_fake_pipeline(
        batch_id="B-TEST",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        checked_at=FIXED_TS,
    )
    pipeline.max_calls = 1
    result = pipeline.run(contexts)
    assert result.summary.counts.accepted == 1
    assert result.summary.counts.skipped_max_calls == 1
    assert result.failures[-1].code.value == "MAX_CALLS_REACHED"
    assert result.summary.provider_calls == 1


def test_provider_calls_log_written(tmp_path: Path) -> None:
    out_dir = tmp_path / "run"
    run_fake(tmp_path, [make_context("SEED-000001", "a")])
    lines = (out_dir / "provider_calls.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["seed_id"] == "SEED-000001"
    assert entry["raw_response"].startswith("{")  # 原始响应留存
    assert entry["model_configured"] and entry["model_reported"]  # 配置声明 vs 服务返回分开
    assert "usage" in entry and "latency_ms" in entry
    # 密钥不出现在留存中
    assert "OPENKB_S2_LLM_API_KEY" not in lines[0]


# ---------------------------------------------------------------------------
# 失败路径（逐条单独记录）
# ---------------------------------------------------------------------------


def test_cannot_generate_recorded(tmp_path: Path) -> None:
    result = run_fake(tmp_path, [make_context("SEED-000001", "a")], mode=FakeMode.CANNOT_GENERATE)
    assert result.summary.counts.cannot_generate == 1
    assert result.summary.counts.accepted == 0
    assert result.failures[0].code.value == "PROVIDER_CANNOT_GENERATE"
    assert "证据材料不足" in result.failures[0].message


def test_invalid_json_recorded(tmp_path: Path) -> None:
    result = run_fake(tmp_path, [make_context("SEED-000001", "a")], mode=FakeMode.INVALID_JSON)
    assert result.summary.counts.parse_failed == 1
    assert result.failures[0].code.value == "PARSE_INVALID_JSON"


def test_reference_broken_recorded(tmp_path: Path) -> None:
    result = run_fake(tmp_path, [make_context("SEED-000001", "a")], mode=FakeMode.REFERENCE_BROKEN)
    assert result.summary.counts.validation_failed == 1
    assert result.failures[0].code.value == "REFERENCE_VALIDATION_FAILED"
    assert result.cases == []


def test_exact_duplicate_rejected(tmp_path: Path) -> None:
    contexts = [make_context("SEED-000001", "a"), make_context("SEED-000002", "b")]
    result = run_fake(tmp_path, contexts, mode=FakeMode.DUPLICATE)
    assert result.summary.counts.accepted == 1
    assert result.summary.counts.duplicate == 1
    assert result.failures[0].code.value == "EXACT_DUPLICATE"
    assert result.failures[0].seed_id == "SEED-000002"  # 第二个重复被拦


def test_mixed_batch_summary_counts(tmp_path: Path) -> None:
    # 手工混排：seed1 正常、seed2 无法生成（两个独立管线目录避免覆盖保护干扰）
    ok = run_fake(tmp_path, [make_context("SEED-000001", "a")], mode=FakeMode.OK, subdir="ok")
    ng = run_fake(
        tmp_path, [make_context("SEED-000002", "b")], mode=FakeMode.CANNOT_GENERATE, subdir="ng"
    )
    assert ok.summary.counts.accepted == 1
    assert ng.summary.counts.cannot_generate == 1


# ---------------------------------------------------------------------------
# 编号机制：重跑防护、既有编号续号、并发声明
# ---------------------------------------------------------------------------


def test_rerun_into_same_dir_rejected(tmp_path: Path) -> None:
    contexts = [make_context("SEED-000001", "a")]
    run_fake(tmp_path, contexts, subdir="run")
    with pytest.raises(RuntimeError, match="禁止重跑覆盖"):
        run_fake(tmp_path, contexts, subdir="run")


def test_existing_ids_loaded_and_skipped(tmp_path: Path) -> None:
    first_dir = tmp_path / "first"
    run_fake(tmp_path, [make_context("SEED-000001", "a")], subdir="first")
    existing = load_existing_case_ids(first_dir)
    assert existing == ["QAD1-0001"]
    # 新目录 + 加载既有编号 → 从 0002 续号，不与已落盘候选撞号
    second = run_fake(
        tmp_path, [make_context("SEED-000002", "b")], subdir="second", existing=existing
    )
    assert [case.case_id for case in second.cases] == ["QAD1-0002"]
    assert second.summary.case_ids["existing_loaded"] == 1


def test_summary_declares_pending_items_and_id_mechanism(tmp_path: Path) -> None:
    result = run_fake(tmp_path, [make_context("SEED-000001", "a")])
    pending = " ".join(result.summary.pending_items)
    assert "scenario" in pending and "语义" in pending  # 未决映射 + 语义去重未实现
    mech = result.summary.id_mechanism
    assert mech["concurrency"] == "仅单进程串行，无文件锁；禁止多进程并发写同一输出目录"
    assert "拒绝执行" in str(mech["rerun_policy"])


def test_real_pipeline_requires_provider_object(tmp_path: Path) -> None:
    # 真实模式入口存在但本轮不调用付费模型：未配置时 ProviderNotConfigured 由 provider 层抛出
    pipeline = GenerationPipeline(
        FakeProvider(),
        batch_id="B-TEST",
        output_dir=tmp_path / "x",
        input_fingerprints=FPS,
        model_name="unused",
        run_mode="fake_provider",
    )
    assert pipeline.is_test_output is True


# ---------------------------------------------------------------------------
# 真实试跑入口（不调用真实模型）
# ---------------------------------------------------------------------------


def test_trial_entrypoint_exists_and_guards(tmp_path: Path) -> None:
    from openkb_eval.datasets.builder.s2_generate import trial

    # 未加 --confirm-intranet 直接拒绝（track=PRIVATE 端点硬约束）
    code = trial.main([])
    assert code == 2


# ---------------------------------------------------------------------------
# 需求 84074：max_calls×SDK重试、dry-run 语义、S3 交接措辞
# ---------------------------------------------------------------------------


def test_sdk_max_retries_recorded_in_summary(tmp_path: Path) -> None:
    result = run_fake(tmp_path, [make_context("SEED-000001", "a")])
    # FakeProvider 无 max_retries 属性 → None；真实 Provider 记录实际值
    assert result.summary.provider["sdk_max_retries"] is None
    from openkb_eval.datasets.builder.s2_generate.provider import OpenAICompatProvider

    assert OpenAICompatProvider(max_retries=0).max_retries == 0
    assert OpenAICompatProvider().max_retries == 1  # 默认有限重试 1


def test_trial_pipeline_disables_sdk_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openkb_eval.datasets.builder.s2_generate import trial
    from tests.unit.test_s2_input_adapter import make_chunk, make_seed, write_batch

    for var in ("OPENKB_S2_LLM_BASE_URL", "OPENKB_S2_LLM_API_KEY", "OPENKB_S2_LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)
    batch = write_batch(
        tmp_path, [make_seed("SEED-000001", ["doc-a#c1"])], [make_chunk("doc-a#c1", "doc-a")]
    )
    no_history = tmp_path / "no_history"
    no_history.mkdir(exist_ok=True)  # 显式空历史目录（新契约：无硬编码默认）
    pipeline, selected = trial.build_trial_pipeline(
        batch_dir=batch, output_dir=tmp_path / "trial_out", existing_dirs=[no_history]
    )
    assert pipeline.provider.max_retries == trial.TRIAL_SDK_MAX_RETRIES == 0  # 试跑关闭自动重试
    assert pipeline.max_calls == 3
    assert selected[0].seed.seed_id == "SEED-000001"


def test_dry_run_no_calls_no_files_reports_missing_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from openkb_eval.datasets.builder.s2_generate import trial
    from tests.unit.test_s2_input_adapter import make_chunk, make_seed, write_batch

    for var in ("OPENKB_S2_LLM_BASE_URL", "OPENKB_S2_LLM_API_KEY", "OPENKB_S2_LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)
    batch = write_batch(
        tmp_path, [make_seed("SEED-000001", ["doc-a#c1"])], [make_chunk("doc-a#c1", "doc-a")]
    )
    out_dir = tmp_path / "trial_out"
    code = trial.main(
        [
            "--confirm-intranet",
            "--dry-run",
            "--batch-dir",
            str(batch),
            "--output-dir",
            str(out_dir),
            "--existing-dirs",
            str(tmp_path),  # 显式历史目录（新契约：未配置即拒绝，无硬编码默认）
        ]
    )
    captured = capsys.readouterr().out
    assert code == 0
    assert "配置未齐备" in captured  # 缺配置只报告不硬失败
    assert "OPENKB_S2_LLM_BASE_URL" in captured and "OPENKB_S2_LLM_API_KEY" in captured
    assert "真实 HTTP 请求 ≤ 3" in captured
    assert not out_dir.exists()  # 不创建输出目录、不生成 candidates.jsonl
    assert "SEED-000001" in captured and "PRIVATE" in captured


# ---------------------------------------------------------------------------
# 需求 84427：认证失败中止 + 合成语料单独测试授权入口
# ---------------------------------------------------------------------------


class AuthFailingProvider:
    """首次调用抛 ProviderAuthError，验证批次停止后续调用。"""

    def __init__(self) -> None:
        self.call_count = 0

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
        self.call_count += 1
        raise ProviderAuthError("401 Unauthorized (test)")


def test_auth_failure_stops_batch(tmp_path: Path) -> None:
    provider = AuthFailingProvider()
    pipeline = GenerationPipeline(
        provider,
        batch_id="B-TEST",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="auth-fail",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_allow_no_budget=True,  # 测试替身场景：受控例外显式开启
    )
    contexts = [make_context(f"SEED-00000{i}", chr(96 + i)) for i in range(1, 4)]
    result = pipeline.run(contexts)
    assert provider.call_count == 1  # 仅第一次真实调用，后续全部停止
    codes = [f.code.value for f in result.failures]
    assert codes[0] == "AUTH_FAILURE_ABORTED"
    assert codes[1:] == ["AUTH_FAILURE_ABORTED", "AUTH_FAILURE_ABORTED"]  # 剩余种子未调用
    assert result.summary.counts.aborted_auth == 3
    assert result.cases == [] and result.facts == []


def test_synthetic_test_flag_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openkb_eval.datasets.builder.s2_generate import trial
    from tests.unit.test_s2_input_adapter import make_chunk, make_seed, write_batch

    # report=None：先不写 s1_report（缺报告即拒——batch_id 必须取自报告字段）
    batch = write_batch(
        tmp_path,
        [make_seed("SEED-000001", ["doc-a#c1"])],
        [make_chunk("doc-a#c1", "doc-a")],
        report=None,
    )
    for var in ("OPENKB_S2_LLM_BASE_URL", "OPENKB_S2_LLM_API_KEY", "OPENKB_S2_LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)

    # 无任何授权参数 → 拒绝
    assert trial.main(["--dry-run", "--batch-dir", str(batch)]) == 2
    # 两参数互斥 → 拒绝
    assert (
        trial.main(
            [
                "--confirm-intranet",
                "--confirm-synthetic-test",
                "--dry-run",
                "--batch-dir",
                str(batch),
            ]
        )
        == 2
    )
    # synthetic-test 但批次缺 s1_report.json → 拒绝（机器校验）
    assert trial.main(["--confirm-synthetic-test", "--dry-run", "--batch-dir", str(batch)]) == 2
    # 补上 mode=synthetic_local 的 s1_report → dry-run 放行（exit 0）
    (batch / "s1_report.json").write_text(
        json.dumps({"schema_version": "1.0", "batch_id": batch.name, "mode": "synthetic_local"}),
        encoding="utf-8",
    )
    assert (
        trial.main(
            [
                "--confirm-synthetic-test",
                "--dry-run",
                "--batch-dir",
                str(batch),
                "--existing-dirs",
                str(tmp_path),  # 显式历史目录（新契约）
            ]
        )
        == 0
    )
    # mode 非 synthetic_local（如 beir_public 批次）→ 该入口拒绝，真实 PRIVATE 限制未放宽
    (batch / "s1_report.json").write_text(
        json.dumps({"schema_version": "1.0", "batch_id": batch.name, "mode": "beir_public"}),
        encoding="utf-8",
    )
    assert trial.main(["--confirm-synthetic-test", "--dry-run", "--batch-dir", str(batch)]) == 2


def test_real_trial_marks_test_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """需求 84427【6】：trial 入口（真实 Provider+合成语料）必须 is_test_output=True。"""
    from openkb_eval.datasets.builder.s2_generate import trial
    from tests.unit.test_s2_input_adapter import make_chunk, make_seed, write_batch

    for var in ("OPENKB_S2_LLM_BASE_URL", "OPENKB_S2_LLM_API_KEY", "OPENKB_S2_LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)
    batch = write_batch(
        tmp_path, [make_seed("SEED-000001", ["doc-a#c1"])], [make_chunk("doc-a#c1", "doc-a")]
    )
    (batch / "s1_report.json").write_text(
        json.dumps({"schema_version": "1.0", "batch_id": batch.name, "mode": "synthetic_local"}),
        encoding="utf-8",
    )
    # 配置齐备后直接构造（build 阶段不发起任何模型调用）
    monkeypatch.setenv("OPENKB_S2_LLM_BASE_URL", "https://x")
    monkeypatch.setenv("OPENKB_S2_LLM_API_KEY", "k")
    monkeypatch.setenv("OPENKB_S2_LLM_MODEL", "m")
    no_history = tmp_path / "no_history"
    no_history.mkdir(exist_ok=True)  # 显式空历史目录（新契约：无硬编码默认）
    pipeline, _ = trial.build_trial_pipeline(
        batch_dir=batch, output_dir=tmp_path / "out2", existing_dirs=[no_history]
    )
    assert pipeline.is_test_output is True  # 真实 Provider + 合成语料试跑 → 测试产出
    assert pipeline.run_mode == "real_provider"
    assert not (tmp_path / "out2").exists()  # 构造阶段零落盘
