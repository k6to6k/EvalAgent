"""运行身份测试（需求 86095）：batch_id 取自 s1_report 明确字段 + run_id 每运行唯一。

全部离线替身，零真实模型调用、零网络：
1. 快照目录改名不影响 batch_id（报告字段为权威）；
2. 报告缺失 / batch_id 字段缺失 → 明确报错；显式 batch_id 与报告冲突 → 拒绝；
3. 同批不同运行 run_id 不同；summary/trace/provider_calls 身份一致；
4. 正式 Case 字段不受影响（case 无 run_id，case_id 机制不变）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate import trial
from openkb_eval.datasets.builder.s2_generate.generate import GenerationPipeline, new_run_id
from openkb_eval.datasets.builder.s2_generate.provider import FakeMode, FakeProvider
from tests.unit.test_s2_generation import FIXED_TS, FPS, make_context
from tests.unit.test_s2_input_adapter import BATCH_ID, make_chunk, make_seed, write_batch

LLM_ENV = {
    "OPENKB_S2_LLM_BASE_URL": "https://x.example/v1",
    "OPENKB_S2_LLM_API_KEY": "k",
    "OPENKB_S2_LLM_MODEL": "m",
}


@pytest.fixture
def env_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in LLM_ENV.items():
        monkeypatch.setenv(name, value)


def _build(tmp_path: Path, batch: Path, out: str = "out", **kw):
    return trial.build_trial_pipeline(
        batch_dir=batch,
        output_dir=tmp_path / out,
        existing_dirs=[tmp_path],
        checked_at=FIXED_TS,
        **kw,
    )


# ---------------------------------------------------------------------------
# ① batch_id 权威来源 = s1_report 明确字段（与目录名解耦）
# ---------------------------------------------------------------------------


def test_snapshot_dir_rename_keeps_batch_id(tmp_path: Path, env_llm) -> None:
    batch = write_batch(
        tmp_path, [make_seed("SEED-000001", ["doc-a#c1"])], [make_chunk("doc-a#c1", "doc-a")]
    )
    renamed = tmp_path / "renamed-snapshot-dir"
    batch.rename(renamed)  # 快照目录改名
    pipeline, _ = _build(tmp_path, renamed)
    assert pipeline.batch_id == BATCH_ID  # 取自报告，非目录名
    assert pipeline.batch_id != renamed.name


def test_missing_report_raises(tmp_path: Path, env_llm) -> None:
    batch = write_batch(
        tmp_path,
        [make_seed("SEED-000001", ["doc-a#c1"])],
        [make_chunk("doc-a#c1", "doc-a")],
        report=None,
    )
    with pytest.raises(ValueError, match="缺少 s1_report.json"):
        _build(tmp_path, batch)


def test_report_without_batch_id_field_raises(tmp_path: Path, env_llm) -> None:
    batch = write_batch(
        tmp_path,
        [make_seed("SEED-000001", ["doc-a#c1"])],
        [make_chunk("doc-a#c1", "doc-a")],
        report={"schema_version": "1.0", "mode": "synthetic_local"},
    )
    with pytest.raises(ValueError, match="缺少明确的 batch_id 字段"):
        _build(tmp_path, batch)


def test_explicit_batch_id_mismatch_refused(tmp_path: Path, env_llm) -> None:
    batch = write_batch(
        tmp_path, [make_seed("SEED-000001", ["doc-a#c1"])], [make_chunk("doc-a#c1", "doc-a")]
    )
    with pytest.raises(ValueError, match="批次冲突"):
        _build(tmp_path, batch, batch_id="B-OTHER")
    # 与报告一致 → 放行
    pipeline, _ = _build(tmp_path, batch, batch_id=BATCH_ID, out="out-ok")
    assert pipeline.batch_id == BATCH_ID


def test_cli_batch_id_conflict_exit_2(tmp_path: Path, env_llm, monkeypatch, capsys) -> None:
    monkeypatch.delenv("OPENKB_S2_EXISTING_DIRS", raising=False)
    batch = write_batch(
        tmp_path, [make_seed("SEED-000001", ["doc-a#c1"])], [make_chunk("doc-a#c1", "doc-a")]
    )
    code = trial.main(
        [
            "--confirm-synthetic-test",
            "--dry-run",
            "--batch-dir",
            str(batch),
            "--output-dir",
            str(tmp_path / "o"),
            "--existing-dirs",
            str(tmp_path),
            "--batch-id",
            "B-MISMATCH",
        ]
    )
    assert code == 2
    assert "批次冲突" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# ② run_id：每运行唯一；身份在各产物一致；不进正式 Case 字段
# ---------------------------------------------------------------------------


def test_run_id_unique_across_runs_same_batch(tmp_path: Path, env_llm) -> None:
    batch = write_batch(
        tmp_path, [make_seed("SEED-000001", ["doc-a#c1"])], [make_chunk("doc-a#c1", "doc-a")]
    )
    p1, _ = _build(tmp_path, batch, out="run-a")
    p2, _ = _build(tmp_path, batch, out="run-b")  # 同批重跑（不同输出目录）
    assert p1.batch_id == p2.batch_id == BATCH_ID  # 批次相同
    assert p1.run_id != p2.run_id  # run_id 不复用
    assert p1.run_id.startswith("run-") and p2.run_id.startswith("run-")
    # 显式 run_id 原样生效
    p3, _ = _build(tmp_path, batch, out="run-c", run_id="run-explicit-001")
    assert p3.run_id == "run-explicit-001"


def test_new_run_id_shape() -> None:
    ids = {new_run_id() for _ in range(50)}
    assert len(ids) == 50  # 无碰撞（每运行唯一）


def _run_fake_pipeline(tmp_path: Path, subdir: str, run_id: str | None = None):
    pipeline = GenerationPipeline(
        FakeProvider(FakeMode.OK),
        batch_id="B-IDENTITY",
        run_id=run_id,
        output_dir=tmp_path / subdir,
        input_fingerprints=FPS,
        model_name="fake",
        run_mode="fake_provider",
        checked_at=FIXED_TS,
    )
    return pipeline, pipeline.run([make_context("SEED-000001", "a")])


def test_identity_consistent_across_artifacts(tmp_path: Path) -> None:
    _, result = _run_fake_pipeline(tmp_path, "run1", run_id="run-identity-001")
    out = tmp_path / "run1"
    summary = json.loads((out / "generation_summary.json").read_text(encoding="utf-8"))
    wrapper = json.loads((out / "candidates.jsonl").read_text(encoding="utf-8"))
    call = json.loads((out / "provider_calls.jsonl").read_text(encoding="utf-8"))
    rid = "run-identity-001"
    assert summary["run_id"] == rid and summary["batch_id"] == "B-IDENTITY"
    assert wrapper["trace"]["run_id"] == rid and wrapper["trace"]["batch_id"] == "B-IDENTITY"
    assert call["run_id"] == rid and call["batch_id"] == "B-IDENTITY"
    # 正式 Case 字段不受影响：case 内无 run_id，case_id 机制不变
    assert "run_id" not in wrapper["case"]
    assert wrapper["case"]["case_id"].startswith("QAD1-")


def test_auto_run_id_when_unspecified(tmp_path: Path) -> None:
    p1, r1 = _run_fake_pipeline(tmp_path, "auto1")
    p2, r2 = _run_fake_pipeline(tmp_path, "auto2")
    assert p1.run_id and p2.run_id and p1.run_id != p2.run_id
    assert r1.summary.run_id == p1.run_id and r2.summary.run_id == p2.run_id
