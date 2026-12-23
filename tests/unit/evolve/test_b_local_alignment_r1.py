"""R1: QA/baseline mapping guard at precheck and retest boundary."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from openkb_eval.evolve.baseline_precheck import qualify_configured_baseline
from openkb_eval.evolve.qa_baseline_mapping import assess_qa_baseline_mapping

TARGET_VERSION = "sha256:66fd36f8cb6523ee4e44f49127eb4710e36a3d7b3f460934dc0d1520ba424304"
CORPUS_FP = "f0c19669712585f7a5798d7a264d8e961e7189e8dd88a78bf7bd3317911cd376"
DATASET_FP = "39660ede35369302ecc037cc7780747f575a714de9ec55cc0c5f7e803823e40a"
DATASET_VERSION = "39660ede35369302"


def _write_store(path: Path, *, docs: list[str], chunks: list[str],
                 sample: int = 220, record_kind: str = "formal",
                 reportable: bool = True, presentation: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    result = {
        "metric_id": "recall_multi_hop", "tested_system": "wiki_zh",
        "adapter_id": "httpjson", "track": "PUBLIC", "value": 0.0,
        "unit": "ratio", "status": "red", "record_kind": record_kind,
        "diagnostic_id": None,
        "qualification": {"reportable": reportable, "reason": None if reportable else "sample"},
        "provenance": {
            "dataset_versions": {"QA-D3": DATASET_VERSION},
            "registry_version": "registry-v1", "scoring_version": "result-policy-v2",
            "trigger_level": "T2", "material_origin": "registered_resources",
            "execution_profile": "deterministic",
            "system_version": TARGET_VERSION,
        },
        "datasets": [{"dataset_id": "QA-D3", "version": DATASET_VERSION,
                      "sampling_strategy": "all", "selected_count": sample}],
        "sample": {"valid_count": sample, "total_count": sample, "excluded_count": 0},
        "coverage": {"complete": True},
        "presentation": {"eligible_by_sample_size": presentation},
    }
    payload = {
        "batch_id": "batch-1",
        "scope": {"tested_system": "wiki_zh", "adapter_id": "httpjson", "track": "PUBLIC"},
        "status": "completed", "started_at": "2026-12-21T08:00:00+00:00",
        "finished_at": "2026-12-21T08:01:00+00:00", "diagnostic_id": None,
        "results": [result],
    }
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT, payload TEXT);"
            "CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT);"
            "CREATE TABLE eval_evidence (evidence_id TEXT PRIMARY KEY, payload TEXT);"
        )
        db.execute("INSERT INTO eval_batches VALUES (?,?,?)", ("batch-1", "wiki_zh", json.dumps(payload)))
        db.execute("INSERT INTO eval_batch_runs VALUES (?,?)", ("batch-1", "RUN-20261221-0001"))
        for index, (doc, chunk) in enumerate(zip(docs, chunks), 1):
            evidence = {
                "evidence_id": f"ev-{index}", "dataset_id": "QA-D3",
                "case_id": f"c-{index}", "probe": "retrieve", "k": 10,
                "metadata": {"response": {"chunks": [{
                    "doc_id": doc, "chunk_id": chunk, "rank": 1, "score": 0.9,
                }]}},
            }
            db.execute("INSERT INTO eval_evidence VALUES (?,?)", (f"ev-{index}", json.dumps(evidence)))
        db.commit()


def _write_qa(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )


def _config(tmp_path: Path, store: Path, qa: Path) -> Path:
    cfg = {
        "kind": "report_store_runner",
        "baseline_store": str(store),
        "baseline_task_id": "RUN-20261221-0001",
        "baseline_batch_id": "batch-1",
        "baseline_system_version": TARGET_VERSION,
        "corpus_fingerprint": CORPUS_FP,
        "dataset_fingerprint": DATASET_FP,
        "dataset_version": DATASET_VERSION,
        "sampling_ref": "all", "qa_path": str(qa), "target_id": "wiki_zh",
        "adapter_id": "httpjson", "track": "PUBLIC", "dataset_id": "QA-D3",
        "metric_ids": ["recall_multi_hop"], "level": "T2", "formal": True,
        "current_version": {"kind": "retrieval_config", "path": str(tmp_path / "target.json"), "target_id": "wiki_zh"},
    }
    path = tmp_path / "retest.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


def test_wrong_identifier_space_is_rejected_even_when_metadata_matches(tmp_path: Path) -> None:
    store = tmp_path / "baseline.db"
    _write_store(store, docs=["wiki_doc_1", "wiki_doc_2", "wiki_doc_3"],
                 chunks=["wiki_chunk_1", "wiki_chunk_2", "wiki_chunk_3"])
    qa = tmp_path / "wrong220.jsonl"
    _write_qa(qa, [
        {"case_id": "c-1", "dataset_id": "QA-D3", "gold_doc_ids": ["16hex-gold-a"], "gold_chunk_ids": ["16hex-chunk-a"]},
        {"case_id": "c-2", "dataset_id": "QA-D3", "gold_doc_ids": ["16hex-gold-b"], "gold_chunk_ids": ["16hex-chunk-b"]},
    ])
    mapping = assess_qa_baseline_mapping(qa, store, dataset_id="QA-D3")
    assert mapping["ok"] is False
    assert "QA_GOLD_DOCS_NOT_IN_BASELINE_CORPUS" in mapping["reasons"]
    assert mapping["counts"]["mapped_cases"] == 0
    report = qualify_configured_baseline(_config(tmp_path, store, qa),
                                         target_version_at_precheck=TARGET_VERSION)
    assert report["qualified"] is False
    assert report["qa_mapping"]["ok"] is False
    assert any("QA_GOLD" in r for r in report["reasons"])
    assert any(c["name"] == "qa_mapping" and c["ok"] is False for c in report["checks"])


def test_positive_mapping_but_sample_gate_still_rejects(tmp_path: Path) -> None:
    store = tmp_path / "baseline.db"
    _write_store(store, docs=["wiki_doc_1"], chunks=["wiki_chunk_1"], sample=21,
                 record_kind="diagnostic", reportable=False, presentation=False)
    qa = tmp_path / "mappable21.jsonl"
    _write_qa(qa, [{"case_id": "c-1", "dataset_id": "QA-D3", "gold_doc_ids": ["wiki_doc_1"]}])
    mapping = assess_qa_baseline_mapping(qa, store, dataset_id="QA-D3")
    assert mapping["ok"] is True, mapping["reasons"]
    assert mapping["counts"]["mapped_cases"] == 1
    report = qualify_configured_baseline(_config(tmp_path, store, qa),
                                         target_version_at_precheck=TARGET_VERSION)
    assert report["qa_mapping"]["ok"] is True
    assert report["qualified"] is False
    assert any("RECORD_KIND_NOT_FORMAL" in r for r in report["reasons"])
    assert any("NOT_REPORTABLE" in r for r in report["reasons"])


def test_empty_gold_or_missing_cases_rejected_by_precheck(tmp_path: Path) -> None:
    store = tmp_path / "baseline.db"
    _write_store(store, docs=["wiki_doc_1"], chunks=["wiki_chunk_1"])
    qa = tmp_path / "empty-gold.jsonl"
    _write_qa(qa, [{"case_id": "c-1", "dataset_id": "QA-D3"}])
    mapping = assess_qa_baseline_mapping(qa, store, dataset_id="QA-D3")
    assert mapping["ok"] is False
    assert "QA_GOLD_IDS_MISSING:1" in mapping["reasons"]
    # only one QA case vs baseline evidence with one row: c-1 exists, but no gold
    report = qualify_configured_baseline(_config(tmp_path, store, qa),
                                         target_version_at_precheck=TARGET_VERSION)
    assert report["qualified"] is False
    assert any("QA_GOLD" in r for r in report["reasons"])


def test_chunk_ownership_violation_is_rejected(tmp_path: Path) -> None:
    store = tmp_path / "baseline.db"
    _write_store(store, docs=["foreign_doc"], chunks=["gold_chunk"])
    qa = tmp_path / "ownership.jsonl"
    _write_qa(qa, [{"case_id": "c-1", "dataset_id": "QA-D3",
                    "gold_doc_ids": ["wiki_doc_1"], "gold_chunk_ids": ["gold_chunk"]}])
    # baseline evidence has gold_chunk under foreign_doc, not gold_doc
    mapping = assess_qa_baseline_mapping(qa, store, dataset_id="QA-D3")
    assert mapping["ok"] is False
    # gold chunk maps to evidence, but owner is not the QA gold doc
    assert "QA_GOLD_CHUNK_OWNERSHIP_VIOLATION:1" in mapping["reasons"]
