"""Unit tests for Scheme A SQLite v1.3 company shared DB assembly & corpus backfill."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
from contextlib import closing

import pytest

from openkb_eval.evolve.company_shared_sync import (
    check_shared_batch_comparability,
    init_empty_v13_shared_db,
    inspect_shared_db,
    sync_report_store_with_corpus_fingerprint,
)

BASELINE_BATCH = "11dadfa2a1324bb387b3d7be9dad9dea"
CORPUS_FP = "e4e06c870a061b1c"


def test_init_empty_v13_shared_db_has_28_tables_zero_rows(tmp_path):
    db_path = tmp_path / "shared_empty.sqlite3"
    info = init_empty_v13_shared_db(db_path)
    assert info["integrity_check"] == "ok"
    assert info["fk_errors"] == 0
    assert info["table_count"] == 28
    assert info["total_rows"] == 0


def test_sync_company_119_idempotent_and_passes_perception_comparability(tmp_path):
    dep_root_raw = os.environ.get("OPENKB_EVAL_MAIN_ROOT", "").strip()
    if not dep_root_raw:
        pytest.skip("OPENKB_EVAL_MAIN_ROOT 未设置")
    report_store = Path(dep_root_raw) / "eval" / "report_store_company_119.db"
    if not report_store.is_file():
        pytest.skip(f"未找到 {report_store}")

    shared_db = tmp_path / "shared_v13_company.sqlite3"
    init_empty_v13_shared_db(shared_db)

    first = sync_report_store_with_corpus_fingerprint(
        report_store,
        shared_db,
        corpus_fingerprint=CORPUS_FP,
        dependency_root=dep_root_raw,
        batch_ids=[BASELINE_BATCH],
    )
    assert first["ok"] is True
    assert first["inspection"]["table_count"] == 28
    assert first["inspection"]["fk_errors"] == 0
    assert first["corpus_backfill"]["updated_rows"] >= 1

    # Second sync must be strictly idempotent
    second = sync_report_store_with_corpus_fingerprint(
        report_store,
        shared_db,
        corpus_fingerprint=CORPUS_FP,
        dependency_root=dep_root_raw,
        batch_ids=[BASELINE_BATCH],
    )
    assert second["ok"] is True
    assert second["sync"]["runs"] == 0
    assert second["sync"]["skipped"] >= 1
    assert second["corpus_backfill"]["updated_rows"] == 0

    # Observation status_light stays 'trend' (never red/yellow/green traffic light for 119 < 200)
    with closing(sqlite3.connect(str(shared_db))) as conn:
        row = conn.execute(
            "SELECT value, sample_size, status_light FROM run_metric WHERE metric_code='recall_in_domain'"
        ).fetchone()
        assert row is not None
        assert abs(float(row[0]) - 0.34729879131139635) < 1e-9
        assert int(row[1]) == 119
        assert row[2] == "trend"

    # PerceptionStage comparability check passes (no missing corpus fingerprint refusal)
    comp = check_shared_batch_comparability(shared_db, baseline_batch_id=BASELINE_BATCH)
    assert comp["ok"] is True
    assert comp["comparison_issue"] is None
    assert comp["current_fingerprints"]["QA-D1"]["corpus"] == CORPUS_FP
    assert inspect_shared_db(shared_db)["integrity_check"] == "ok"
