"""十篇全合成文档的 S1 集成验收。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.batch import BatchStatus
from openkb_eval.datasets.builder.errors import CorpusIngestError, QualityGateError
from openkb_eval.datasets.builder.io import read_json
from openkb_eval.datasets.builder.s1_corpus.models import PipelineConfig
from openkb_eval.datasets.builder.s1_corpus.pipeline import run_s1, verify_s1_outputs
from tests.helpers.synthetic_s1 import write_demo_documents

NOW = datetime(2026, 10, 26, tzinfo=UTC)
MIX = {"same_domain": 0.5, "cross_domain": 0.2, "multi_hop": 0.1, "aggregation": 0.2}


def _config(root: Path, quota: int = 10) -> PipelineConfig:
    return PipelineConfig(
        batch_id="B-2026-10-26",
        data_root=root / "data",
        scenario_mix=MIX,
        seed_quota=quota,
        chunk_tokens=32,
        overlap_tokens=8,
        min_quality=0.5,
        operator="陈宇",
    )


def test_ten_document_s1_demo_produces_four_auditable_artifacts(tmp_path: Path) -> None:
    input_path = tmp_path / "input.jsonl"
    write_demo_documents(input_path)
    artifacts = run_s1(_config(tmp_path), input_path, now=NOW)
    names = {
        "corpus.jsonl",
        "seed_queue.jsonl",
        "s1_report.json",
        "pii_mask_log.jsonl",
        "dedup_map.jsonl",
    }
    assert names == {path.name for path in artifacts.batch_dir.iterdir()}
    assert len(artifacts.seeds) == 10
    assert len(artifacts.corpus) >= 10
    assert artifacts.report.gates.license_traceable
    assert artifacts.report.gates.pii_processed
    assert artifacts.report.gates.scenario_mix_satisfied
    assert artifacts.report.counts.input_documents == 10
    assert artifacts.report.counts.pii_replacements == 20
    assert artifacts.report.actual_scenario_mix == MIX
    assert artifacts.report.quality_model_status == "not_implemented"
    assert artifacts.report.near_dedup_status == "not_implemented"
    assert len(artifacts.pii_records) == 20
    verify_s1_outputs(artifacts.batch_dir, 10)
    state = read_json(tmp_path / "data/_meta/batch_state.json")
    assert state["batches"]["B-2026-10-26"]["status"] == BatchStatus.S1_COMPLETED.value
    report_text = (artifacts.batch_dir / "s1_report.json").read_text(encoding="utf-8")
    assert "13912345678" not in report_text
    assert "synthetic@example.com" not in report_text


def test_same_inputs_produce_identical_seeds_in_new_batch(tmp_path: Path) -> None:
    input_path = tmp_path / "input.jsonl"
    write_demo_documents(input_path)
    first = run_s1(_config(tmp_path), input_path, now=NOW)
    config = _config(tmp_path).model_copy(update={"batch_id": "B-2026-10-27"})
    second = run_s1(config, input_path, now=NOW)
    assert [seed.model_dump(mode="json") for seed in first.seeds] == [
        seed.model_dump(mode="json") for seed in second.seeds
    ]


def test_invalid_input_marks_batch_failed_without_s1_artifacts(tmp_path: Path) -> None:
    input_path = tmp_path / "invalid.jsonl"
    input_path.write_text("{not-json}\n", encoding="utf-8")
    with pytest.raises(CorpusIngestError):
        run_s1(_config(tmp_path), input_path, now=NOW)
    state = read_json(tmp_path / "data/_meta/batch_state.json")
    assert state["batches"]["B-2026-10-26"]["status"] == BatchStatus.S1_FAILED.value
    assert not (tmp_path / "data/corpus_pool/B-2026-10-26/corpus.jsonl").exists()


def test_near_deduplicator_is_rejected_before_creating_batch(tmp_path: Path) -> None:
    class StubNearDeduplicator:
        def is_near_duplicate(self, text: str, previous_texts: list[str]) -> bool:
            return False

    input_path = tmp_path / "input.jsonl"
    write_demo_documents(input_path)
    with pytest.raises(QualityGateError, match="近重复去重尚未实现可审计留痕"):
        run_s1(
            _config(tmp_path),
            input_path,
            now=NOW,
            near_deduplicator=StubNearDeduplicator(),
        )
    assert not (tmp_path / "data/_meta/batch_state.json").exists()
    assert not (tmp_path / "data/corpus_pool/B-2026-10-26").exists()


def test_quota_shortfall_marks_batch_failed(tmp_path: Path) -> None:
    input_path = tmp_path / "input.jsonl"
    write_demo_documents(input_path)
    with pytest.raises(QualityGateError):
        run_s1(_config(tmp_path, quota=1000), input_path, now=NOW)
    state = read_json(tmp_path / "data/_meta/batch_state.json")
    assert state["batches"]["B-2026-10-26"]["status"] == BatchStatus.S1_FAILED.value
