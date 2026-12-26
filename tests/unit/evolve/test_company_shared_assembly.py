"""Unit tests for Scheme A SQLite v1.3 company shared DB assembly & corpus backfill."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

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


def test_assemble_company_shared_db_cli_and_two_batch_comparability(tmp_path, capsys):
    dep_root_raw = os.environ.get("OPENKB_EVAL_MAIN_ROOT", "").strip()
    if not dep_root_raw:
        pytest.skip("OPENKB_EVAL_MAIN_ROOT 未设置")
    report_store = Path(dep_root_raw) / "eval" / "report_store_company_119.db"
    if not report_store.is_file():
        pytest.skip(f"未找到 {report_store}")

    import sys

    scripts_dir = str(Path(__file__).resolve().parents[3] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import assemble_company_shared_db as cli

    out_db = tmp_path / "cli_shared_v13.sqlite3"
    rc = cli.main([
        "--out", str(out_db),
        "--report-store", str(report_store),
        "--dependency-root", dep_root_raw,
        "--corpus-fingerprint", CORPUS_FP,
        "--verify-comparability",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["ok"] is True
    assert cli_out["idempotency_check"]["idempotent"] is True

    # Copy report store and add a second distinct batch with same QA-D1 dataset fingerprint
    second_store = tmp_path / "two_batches.db"
    second_store.write_bytes(report_store.read_bytes())
    second_batch = "bb22cc33dd44ee55ff66778899001122"
    with closing(sqlite3.connect(str(second_store))) as conn:
        raw_payload = conn.execute(
            "SELECT payload FROM eval_batches WHERE batch_id = ?", (BASELINE_BATCH,)
        ).fetchone()[0]
        payload = json.loads(raw_payload)
        payload["batch_id"] = second_batch
        payload["started_at"] = "2026-12-26T02:00:00+00:00"
        payload["finished_at"] = "2026-12-26T02:01:00+00:00"
        ref_map: dict[str, str] = {}
        new_evidence = []
        for ev in payload.get("evidence") or []:
            if isinstance(ev, dict) and ev.get("evidence_id"):
                old_id = str(ev["evidence_id"])
                new_id = f"b2-{old_id}"
                ref_map[old_id] = new_id
                ev_copy = dict(ev)
                ev_copy["evidence_id"] = new_id
                new_evidence.append(ev_copy)
        if new_evidence:
            payload["evidence"] = new_evidence
        for item in payload.get("results") or []:
            item["batch_id"] = second_batch
            if item.get("evidence_refs"):
                item["evidence_refs"] = [ref_map.get(str(r), f"b2-{r}") for r in item["evidence_refs"]]
        conn.execute(
            "INSERT INTO eval_batches(batch_id, task_id, payload) VALUES (?, ?, ?)",
            (second_batch, "fastgpt_company_insurance", json.dumps(payload, ensure_ascii=False)),
        )
        conn.execute(
            "INSERT INTO eval_batch_runs(batch_id, run_id) VALUES (?, ?)",
            (second_batch, "RUN-20261226-0002"),
        )
        conn.commit()

    sync_two = sync_report_store_with_corpus_fingerprint(
        second_store,
        out_db,
        corpus_fingerprint=CORPUS_FP,
        dependency_root=dep_root_raw,
        batch_ids=[second_batch],
    )
    assert sync_two["ok"] is True

    with closing(sqlite3.connect(str(out_db))) as conn:
        lights = conn.execute(
            "SELECT r.run_code, rm.status_light FROM run_metric rm JOIN run r ON r.id = rm.run_id "
            "WHERE rm.metric_code = 'recall_in_domain' ORDER BY r.run_code"
        ).fetchall()
    by_code = {code: light for code, light in lights}
    assert by_code[BASELINE_BATCH] == "trend"
    assert by_code[second_batch] == "trend"

    comp_two = check_shared_batch_comparability(
        out_db, baseline_batch_id=BASELINE_BATCH, current_batch_id=second_batch,
    )
    assert comp_two["ok"] is True
    assert comp_two["comparison_issue"] is None
    assert comp_two["baseline_fingerprints"]["QA-D1"]["corpus"] == CORPUS_FP
    assert comp_two["current_fingerprints"]["QA-D1"]["corpus"] == CORPUS_FP
