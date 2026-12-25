"""R2 回归：precheck 数据范围修复（dataset_id 过滤 + baseline 批次证据 + 历史残留 + Token）。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from openkb_eval.evolve.qa_baseline_mapping import assess_qa_baseline_mapping


def _evidence(case_id: str, dataset_id: str = "QA-D1") -> dict:
    return {
        "evidence_id": f"ev-{case_id}", "dataset_id": dataset_id,
        "case_id": case_id, "probe": "retrieve", "k": 5, "attempts": 1,
        "error_codes": [], "payload_digest": "x",
        "metadata": {"response": {"chunks": [
            {"doc_id": f"doc-{case_id}", "chunk_id": f"chunk-{case_id}"},
        ]}},
    }


def _write_store(path: Path, *, batch_evidence: list[dict],
                 evidence_table: list[dict] | None = None) -> None:
    """含 eval_batches.payload.evidence（内嵌）与可选 eval_evidence 表。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "batch_id": "batch-1",
        "scope": {"tested_system": "fastgpt", "adapter_id": "fg_whitebox", "track": "PUBLIC"},
        "status": "completed", "started_at": "2026-12-21T08:00:00+00:00",
        "finished_at": "2026-12-21T08:01:00+00:00", "diagnostic_id": None,
        "results": [], "evidence": batch_evidence,
    }
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT, payload TEXT);"
            "CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT);"
            "CREATE TABLE eval_evidence (evidence_id TEXT PRIMARY KEY, payload TEXT);"
        )
        db.execute("INSERT INTO eval_batches VALUES (?,?,?)",
                   ("batch-1", "openkb-eval", json.dumps(payload)))
        db.execute("INSERT INTO eval_batch_runs VALUES (?,?)", ("batch-1", "RUN-20261220-0002"))
        for e in evidence_table or []:
            db.execute("INSERT INTO eval_evidence VALUES (?,?)",
                       (e["evidence_id"], json.dumps(e)))
        db.commit()


def _write_qa(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8",
    )


def _assess(qa, store, *, dataset_id="QA-D1", batch_id="batch-1"):
    return assess_qa_baseline_mapping(
        qa, store, dataset_id=dataset_id, task_id="RUN-20261220-0002",
        batch_id=batch_id, require_gold=False, require_evidence=False,
    )


def test_751_volume_filtered_to_dataset_220(tmp_path: Path) -> None:
    """751 题混合卷按 dataset_id 过滤为 QA-D1 的 220 题参与比对。"""
    qa_rows = []
    for i in range(220):
        qa_rows.append({"case_id": f"local-qa-d1-{i:03d}", "dataset_id": "QA-D1",
                        "gold_doc_ids": [f"doc-local-qa-d1-{i:03d}"], "gold_chunk_ids": [f"chunk-local-qa-d1-{i:03d}"]})
    for i in range(220):
        qa_rows.append({"case_id": f"expanded-qa-d2-{i:03d}", "dataset_id": "QA-D2"})
    for i in range(5):
        qa_rows.append({"case_id": f"syn-d5-{i:03d}", "dataset_id": "QA-D5"})
    qa_rows.append({"case_id": "sec-x", "dataset_id": "SEC-D1"})
    qa = tmp_path / "mixed.jsonl"
    _write_qa(qa, qa_rows)

    store = tmp_path / "b.db"
    batch_evidence = [_evidence(f"local-qa-d1-{i:03d}") for i in range(220)]
    _write_store(store, batch_evidence=batch_evidence)

    r = _assess(qa, store)
    assert r["ok"] is True, r["reasons"]
    assert r["counts"]["qa_cases"] == 220
    assert r["counts"]["baseline_cases"] == 220
    assert r["counts"]["mapped_cases"] == 220


def test_duplicate_id_in_other_dataset_not_reported(tmp_path: Path) -> None:
    """syn-d5 重复 ID 属于 QA-D5/BUSINESS，不参与 QA-D1 比对，不产生误报。"""
    qa = tmp_path / "dup.jsonl"
    _write_qa(qa, [
        {"case_id": "local-qa-d1-001", "dataset_id": "QA-D1", "gold_doc_ids": ["doc-local-qa-d1-001"]},
        {"case_id": "syn-d5-001", "dataset_id": "QA-D5"},
        {"case_id": "syn-d5-001", "dataset_id": "BUSINESS"},
    ])
    store = tmp_path / "b.db"
    _write_store(store, batch_evidence=[_evidence("local-qa-d1-001")])
    r = _assess(qa, store)
    assert r["ok"] is True, r["reasons"]
    assert not any("QA_CASE_ID_DUPLICATE" in x for x in r["reasons"])


def test_historical_wiki_evidence_not_polluting(tmp_path: Path) -> None:
    """eval_evidence 表混入历史 hg 残留，但按 batch_id 读内嵌证据时不污染比对。"""
    qa = tmp_path / "qa.jsonl"
    _write_qa(qa, [{"case_id": "local-qa-d1-001", "dataset_id": "QA-D1",
                    "gold_doc_ids": ["doc-local-qa-d1-001"], "gold_chunk_ids": ["chunk-local-qa-d1-001"]}])
    store = tmp_path / "b.db"
    # 内嵌证据只有当前批次 1 题；eval_evidence 表混入 18 个历史 hg 残留。
    _write_store(store, batch_evidence=[_evidence("local-qa-d1-001")],
                 evidence_table=[_evidence(f"hg-{i:04d}") for i in range(1, 19)])
    r = _assess(qa, store)
    assert r["ok"] is True, r["reasons"]
    assert r["counts"]["baseline_cases"] == 1  # 不含历史 hg
    assert not any("BASELINE_CASES_NOT_IN_QA" in x for x in r["reasons"])


def test_real_extra_case_still_blocks(tmp_path: Path) -> None:
    """当前批次证据里出现题库没有的 case（真实错配）必须仍然阻断。"""
    qa = tmp_path / "qa.jsonl"
    _write_qa(qa, [{"case_id": "local-qa-d1-001", "dataset_id": "QA-D1",
                    "gold_doc_ids": ["doc-local-qa-d1-001"], "gold_chunk_ids": ["chunk-local-qa-d1-001"]}])
    store = tmp_path / "b.db"
    # 内嵌证据里多一个题库没有的 case（真实错配）。
    _write_store(store, batch_evidence=[
        _evidence("local-qa-d1-001"), _evidence("unexpected-extra-case"),
    ])
    r = _assess(qa, store)
    assert r["ok"] is False
    assert "BASELINE_CASES_NOT_IN_QA:1" in r["reasons"]


def test_missing_token_still_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """缺少运行时令牌环境变量时，复测装配仍然阻断。"""
    from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider

    monkeypatch.delenv("OPENKB_EVAL_TEST_MISSING_TOKEN", raising=False)
    with pytest.raises(ValueError, match="缺少运行时令牌环境变量"):
        ReportStoreRetestProvider(
            baseline_store=tmp_path / "x.db", baseline_task_id="RUN-20261221-0001",
            baseline_batch_id="b", baseline_system_version="sha256:x",
            current_version=lambda: "sha256:x",
            dependency_root=tmp_path, adapter_config=tmp_path / "a.yaml",
            base_url="http://127.0.0.1:8110", qa_path=tmp_path / "q.jsonl",
            dataset_id="QA-D1", dataset_version="v", target_id="fastgpt",
            adapter_id="fg_whitebox", track="PUBLIC", metric_ids=["recall_in_domain"],
            retests_dir=tmp_path / "r", token_env="OPENKB_EVAL_TEST_MISSING_TOKEN",
        )
