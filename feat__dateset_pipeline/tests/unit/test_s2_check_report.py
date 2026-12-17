"""S2 输入检查记录与批次汇总测试（落盘文件与 S1 产物严格分离）。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.check_report import (
    COUNTS_NOTES,
    RECORDS_FILENAME,
    SUMMARY_FILENAME,
    BatchCheckSummary,
    SeedCheckRecord,
    write_check_report,
)

FIXED_TS = datetime(2026, 10, 29, 0, 0, 0)


def make_records() -> list[SeedCheckRecord]:
    return [
        SeedCheckRecord(
            batch_id="B-TEST",
            seed_id="SEED-000001",
            status="ok",
            message="通过检查；证据池文档 1 篇",
            source_file="B-TEST/seed_queue.jsonl",
            line_no=1,
        ),
        SeedCheckRecord(
            batch_id="B-TEST",
            seed_id=None,  # 无法解析 seed_id：保留文件名与行号
            status="error",
            code="JSON_PARSE",
            field=None,
            message="JSON 解析失败",
            source_file="B-TEST/seed_queue.jsonl",
            line_no=2,
        ),
        SeedCheckRecord(
            batch_id="B-TEST",
            seed_id="SEED-000003",
            chunk_id="doc-b#c1",
            status="error",
            code="MISSING_CHUNK_REF",
            field=None,
            message="chunk 未在 corpus.jsonl 找到：doc-b#c1",
            source_file="B-TEST/seed_queue.jsonl",
            line_no=3,
        ),
        SeedCheckRecord(
            batch_id="B-TEST",
            seed_id="SEED-000004",
            status="skip",
            code="INAPPLICABLE_TARGET",
            field="target_datasets",
            message="目标数据集 ['QA-D2'] 不含 QA-D1",
            source_file="B-TEST/seed_queue.jsonl",
            line_no=4,
        ),
    ]


def make_summary() -> BatchCheckSummary:
    return BatchCheckSummary(
        batch_id="B-TEST",
        dataset_id="QA-D1",
        checked_at=FIXED_TS,
        scanned=4,
        applicable=3,
        skipped=1,
        error=2,
        valid=1,
        selected=1,
        max_seeds=10,
        quota={"configured": False, "status": "not_configured", "note": "正式配额检查未配置"},
        error_code_counts={"JSON_PARSE": 1, "MISSING_CHUNK_REF": 1},
        skip_reason_counts={"INAPPLICABLE_TARGET": 1},
        complete=False,
    )


def test_record_fields_roundtrip() -> None:
    record = make_records()[1]
    data = record.model_dump(mode="json")
    restored = SeedCheckRecord.model_validate(data)
    assert restored == record
    assert restored.seed_id is None
    assert restored.line_no == 2


def test_summary_roundtrip_and_notes() -> None:
    summary = make_summary()
    restored = BatchCheckSummary.model_validate(summary.model_dump(mode="json"))
    assert restored == summary
    assert restored.counts_notes == list(COUNTS_NOTES)  # 计数口径随汇总携带
    assert restored.quota["status"] == "not_configured"


def test_write_check_report_files(tmp_path: Path) -> None:
    records = make_records()
    summary = make_summary()
    records_path, summary_path = write_check_report(records, summary, tmp_path)
    assert records_path.name == RECORDS_FILENAME
    assert summary_path.name == SUMMARY_FILENAME
    lines = records_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 4
    restored_records = [SeedCheckRecord.model_validate(json.loads(line)) for line in lines]
    assert restored_records == records
    restored_summary = BatchCheckSummary.model_validate(
        json.loads(summary_path.read_text(encoding="utf-8"))
    )
    assert restored_summary == summary
