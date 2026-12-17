"""S1 许可、PII、切片和分层采样单元测试。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.errors import (
    ConfigurationError,
    CorpusIngestError,
    QualityGateError,
)
from openkb_eval.datasets.builder.s1_corpus.chunking import sliding_windows
from openkb_eval.datasets.builder.s1_corpus.ingest import load_authorized_jsonl
from openkb_eval.datasets.builder.s1_corpus.models import (
    PipelineConfig,
    SourceDocument,
    SourceKind,
    Track,
)
from openkb_eval.datasets.builder.s1_corpus.pii import mask_text
from openkb_eval.datasets.builder.s1_corpus.sampling import allocate_quotas, select_seeds
from tests.helpers.synthetic_s1 import synthetic_document, write_demo_documents

NOW = datetime(2026, 10, 26, tzinfo=UTC)


def _config(root: Path, quota: int = 10) -> PipelineConfig:
    return PipelineConfig(
        batch_id="B-2026-10-26",
        data_root=root,
        scenario_mix={
            "same_domain": 0.5,
            "cross_domain": 0.2,
            "multi_hop": 0.1,
            "aggregation": 0.2,
        },
        seed_quota=quota,
        chunk_tokens=32,
        overlap_tokens=8,
        min_quality=0.5,
        operator="陈宇",
    )


def _write(path: Path, documents: list[SourceDocument]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for document in documents:
            handle.write(json.dumps(document.model_dump(mode="json"), ensure_ascii=False) + "\n")


def test_ten_synthetic_documents_pass_license_and_digest(tmp_path: Path) -> None:
    path = tmp_path / "input.jsonl"
    write_demo_documents(path)
    documents = load_authorized_jsonl(path)
    assert len(documents) == 10
    # 合成 demo 全为私有快照（cross_domain 也不再硬标 BEIR/PUBLIC，见来源标注硬规矩 §3.1）
    assert sum(document.track is Track.PUBLIC for document in documents) == 0
    assert sum(document.track is Track.PRIVATE for document in documents) == 10
    # 合成内容一律标 synthetic，不冒充原生来源
    assert all(document.provenance.classification == "synthetic" for document in documents)
    assert all(document.provenance.kind.name == "AUTHORIZED_SNAPSHOT" for document in documents)


@pytest.mark.parametrize("license_verified", [False, True])
def test_missing_or_unverified_license_is_rejected(tmp_path: Path, license_verified: bool) -> None:
    document = synthetic_document(1, license_verified=license_verified, license_name="UNKNOWN")
    path = tmp_path / "input.jsonl"
    _write(path, [document])
    with pytest.raises(CorpusIngestError):
        load_authorized_jsonl(path)


def test_content_digest_mismatch_is_rejected(tmp_path: Path) -> None:
    document = synthetic_document(1)
    document.provenance.content_sha256 = hashlib.sha256(b"other").hexdigest()
    path = tmp_path / "input.jsonl"
    _write(path, [document])
    with pytest.raises(CorpusIngestError):
        load_authorized_jsonl(path)


def test_redteam_original_and_invalid_tracks_are_rejected(tmp_path: Path) -> None:
    redteam = synthetic_document(1, kind=SourceKind.REDTEAM)
    beir_private = synthetic_document(
        2, kind=SourceKind.BEIR, track=Track.PRIVATE, license_name="CC-BY-4.0"
    )
    private_public = synthetic_document(3, track=Track.PUBLIC, target_datasets=["QA-D2"])
    for number, document in enumerate((redteam, beir_private, private_public), start=1):
        path = tmp_path / f"invalid-{number}.jsonl"
        _write(path, [document])
        with pytest.raises(CorpusIngestError):
            load_authorized_jsonl(path)


def test_qa_d4c_requires_qa_d1_source(tmp_path: Path) -> None:
    path = tmp_path / "input.jsonl"
    _write(path, [synthetic_document(1, target_datasets=["QA-D4C"])])
    with pytest.raises(CorpusIngestError):
        load_authorized_jsonl(path)


def test_pii_replacement_is_deterministic_and_log_has_no_values() -> None:
    text = "synthetic@example.com 13912345678 11010519491231002X"
    first, records = mask_text(text, "doc-1")
    second, _ = mask_text(text, "doc-1")
    assert first == second
    assert "13912345678" not in first
    assert "synthetic@example.com" not in first
    assert sum(record.replacement_count for record in records) == 3
    serialized = json.dumps([record.model_dump(mode="json") for record in records])
    assert "13912345678" not in serialized
    assert "synthetic@example.com" not in serialized
    assert len(mask_text(text.replace("13912345678", "139 1234 5678"), "doc-1")[0]) > 0


def test_clean_text_has_no_pii_record() -> None:
    text, records = mask_text("synthetic ordinary words", "doc-1")
    assert text == "synthetic ordinary words"
    assert records == []


def test_sliding_window_respects_overlap_and_drops_empty_tail() -> None:
    assert sliding_windows(list(range(10)), 4, 2) == [(0, 4), (2, 6), (4, 8), (6, 10)]
    with pytest.raises(ConfigurationError):
        sliding_windows([1, 2], 2, 2)


def test_quota_allocation_is_exact() -> None:
    quotas = allocate_quotas(
        10, {"same_domain": 0.5, "cross_domain": 0.2, "multi_hop": 0.1, "aggregation": 0.2}
    )
    assert quotas == {"same_domain": 5, "cross_domain": 2, "multi_hop": 1, "aggregation": 2}
    assert sum(quotas.values()) == 10


def test_dedup_map_resolves_dropped_window_to_retained_doc_and_chunk(tmp_path: Path) -> None:
    from openkb_eval.datasets.builder.s1_corpus.pipeline import _build_chunks

    first = synthetic_document(1, text="shared words " + " ".join(f"w{i}" for i in range(30)))
    second = synthetic_document(2, text=first.text)
    config = _config(tmp_path, quota=2).model_copy(update={"scenario_mix": {"same_domain": 1.0}})
    chunks, _, duplicate_count, _, dedup_map = _build_chunks([first, second], config, None)

    assert duplicate_count == len(dedup_map) > 0
    assert len({record.chunk_ref for record in dedup_map}) == len(dedup_map)
    by_id = {chunk.chunk_id: chunk for chunk in chunks}
    for record in dedup_map:
        assert record.kept_doc_id == first.doc_id
        assert by_id[record.kept_chunk_id].doc_id == record.kept_doc_id
        assert record.chunk_ref not in by_id


def test_dedup_map_also_resolves_retained_table_chunk(tmp_path: Path) -> None:
    from openkb_eval.datasets.builder.s1_corpus.pipeline import _build_chunks

    text = "intro words\n[TABLE_START]\n| A | B |\n| --- | --- |\n| 1 | 2 |\n[TABLE_END]"
    first = synthetic_document(1, text=text)
    second = synthetic_document(2, text=text)
    config = _config(tmp_path, quota=2).model_copy(update={"scenario_mix": {"same_domain": 1.0}})
    chunks, _, duplicate_count, _, dedup_map = _build_chunks([first, second], config, None)

    assert duplicate_count == len(dedup_map) > 0
    table = next(chunk for chunk in chunks if "[TABLE_START]" in chunk.text)
    assert any(record.kept_chunk_id == table.chunk_id for record in dedup_map)


def test_sampling_is_repeatable_and_shortfall_is_explicit() -> None:
    documents = [synthetic_document(number) for number in range(1, 5)]
    from openkb_eval.datasets.builder.s1_corpus.pipeline import _build_chunks

    config = _config(Path("unused"), quota=4)
    config = config.model_copy(update={"scenario_mix": {"same_domain": 1.0}})
    chunks, _, _, _, _ = _build_chunks(documents, config, None)
    first, shortfalls = select_seeds(chunks, 4, {"same_domain": 1.0}, 7, NOW)
    second, _ = select_seeds(chunks, 4, {"same_domain": 1.0}, 7, NOW)
    assert [seed.chunk_ids for seed in first] == [seed.chunk_ids for seed in second]
    assert shortfalls == {}
    with pytest.raises(QualityGateError, match="配额不足"):
        select_seeds(chunks, 4, {"same_domain": 0.5, "cross_domain": 0.5}, 7, NOW)
