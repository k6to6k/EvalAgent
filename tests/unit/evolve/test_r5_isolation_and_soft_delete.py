"""Regression tests for R5 cross-report evidence isolation and soft-deleted runs."""

from __future__ import annotations

import pytest

from openkb_eval.evolve.management.common import ApiError
from openkb_eval.evolve.management.reports import Reports
from openkb_eval.evolve.management.service import ManagementService


def _seed_base_run(conn, *, run_code: str = "RUN-20261222-0004-BASELINE") -> tuple[int, int]:
    now = "2026-12-25T10:00:00+00:00"
    conn.execute(
        "INSERT INTO system(system_code, name, description, status, operator, created_at, updated_at) "
        "VALUES ('sys-1', 'sys-1', 'test', 'active', 'test', ?, ?)",
        (now, now),
    )
    sys_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.execute(
        "INSERT INTO adapter(adapter_code, system_id, name, mode, version, endpoint, token_configured, "
        "probes_available, negotiation_status, status, operator, created_at, updated_at) "
        "VALUES ('adp-1', ?, 'adp-1', 'whitebox', '1.0.0', '', 0, '[]', 'done', 'active', 'test', ?, ?)",
        (sys_id, now, now),
    )
    adp_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.execute(
        "INSERT INTO run(run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot, level, trigger_mode, "
        "status, metric_total, metric_done, operator, started_at, finished_at, created_at) "
        "VALUES (?, ?, 'adp-1', 'adp-1', 'T1', 'manual', 'completed', 1, 1, 'test', ?, ?, ?)",
        (run_code, adp_id, now, now, now),
    )
    run_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.commit()
    return adp_id, run_id


def test_r5_report_evidence_isolated_across_reports_on_same_run(tmp_path):
    svc = ManagementService(tmp_path / "r5_isolation.sqlite")
    try:
        conn = svc.connection
        now = "2026-12-25T10:00:00+00:00"
        adp_id, run_id = _seed_base_run(conn)
        conn.execute(
            "INSERT INTO event(event_code, metric_code, adapter_id, run_id, metric_value, target_value, "
            "breach_value, breach_desc, level, status, created_at, target_id, trigger_type, summary) "
            "VALUES ('EVT-01', 'recall_in_domain', ?, ?, 0.35, 0.85, -0.50, 'below target', 'T1', "
            "'open', ?, 'sys-1', 'metric_drop', 'recall drop')",
            (adp_id, run_id, now),
        )
        # Create two distinct R5 reports referencing the same run_id
        conn.execute(
            "INSERT INTO report(report_code, report_type, title, adapter_id, run_id, summary, status, created_at) "
            "VALUES ('R5-A', 'R5', 'A', ?, ?, 'sum A', 'published', ?)",
            (adp_id, run_id, now),
        )
        rep_a = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO report(report_code, report_type, title, adapter_id, run_id, summary, status, created_at) "
            "VALUES ('R5-B', 'R5', 'B', ?, ?, 'sum B', 'published', ?)",
            (adp_id, run_id, now),
        )
        rep_b = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

        # Insert evidence for A and evidence for B
        conn.execute(
            "INSERT INTO evidence(evidence_code, evidence_type, title, detail, related_run_id, created_at) "
            "VALUES ('EV-A-1', 'metric', 'A ev', 'detail A', ?, ?)",
            (run_id, now),
        )
        ev_a = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO evidence(evidence_code, evidence_type, title, detail, related_run_id, created_at) "
            "VALUES ('EV-B-1', 'metric', 'B ev', 'detail B', ?, ?)",
            (run_id, now),
        )
        ev_b = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

        conn.execute("INSERT INTO report_evidence(report_id, evidence_id, seq) VALUES (?, ?, 1)", (rep_a, ev_a))
        conn.execute("INSERT INTO report_evidence(report_id, evidence_id, seq) VALUES (?, ?, 1)", (rep_b, ev_b))
        conn.commit()

        store = Reports(conn)
        detail_a = store.detail("R5-A")
        detail_b = store.detail("R5-B")

        assert [item["id"] for item in detail_a["evidence_chain"]] == ["EV-A-1"]
        assert [item["id"] for item in detail_b["evidence_chain"]] == ["EV-B-1"]
    finally:
        svc.close()


def test_find_run_allows_missing_meta_and_rejects_soft_deleted_with_2001(tmp_path):
    svc = ManagementService(tmp_path / "soft_delete.sqlite")
    try:
        conn = svc.connection
        _adp_id, run_id = _seed_base_run(conn, run_code="RUN-20261222-0004-BASELINE")

        # Historical run without management_run_meta row is readable by both id and run_code
        found_by_code = svc._find_run("RUN-20261222-0004-BASELINE")  # noqa: SLF001
        found_by_id = svc._find_run(run_id)  # noqa: SLF001
        assert int(found_by_code["id"]) == run_id
        assert str(found_by_id["run_code"]) == "RUN-20261222-0004-BASELINE"

        # Soft-deleting in management_run_meta must strictly return ApiError(2001) (HTTP 404)
        conn.execute(
            "INSERT INTO management_run_meta(run_id, deleted_at, created_ts) "
            "VALUES (?, '2026-12-26T00:00:00+00:00', 1735171200.0)",
            (run_id,),
        )
        conn.commit()

        with pytest.raises(ApiError) as exc_code:
            svc._find_run("RUN-20261222-0004-BASELINE")  # noqa: SLF001
        assert exc_code.value.code == 2001

        with pytest.raises(ApiError) as exc_id:
            svc._find_run(run_id)  # noqa: SLF001
        assert exc_id.value.code == 2001
    finally:
        svc.close()
