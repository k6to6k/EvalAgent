"""Unit tests for archive caliber metadata, dynamic observation labels, and UI notices."""
from __future__ import annotations

import importlib.util
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from openkb_eval.evolve.company_shared_sync import init_empty_v13_shared_db
from openkb_eval.evolve.management.evidence_trace import query_evolution_archive

ROOT = Path(__file__).resolve().parents[3]


def _load_formal_server():
    spec = importlib.util.spec_from_file_location("_formal_server_wave2_test", str(ROOT / "formal_server.py"))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _ArchiveServiceStub:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._connection = conn

    def _now(self) -> datetime:
        return datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

    def _same_db_formal_reader(self):
        return None

    def _rollback_recovery_entries(self):
        return [], 0

    def _formal_verification_entries(self):
        return [], 0


def _make_archive_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE event(id INTEGER PRIMARY KEY, event_code TEXT, target_id TEXT);
        CREATE TABLE evolution_loop(
            id INTEGER PRIMARY KEY, loop_code TEXT, level TEXT, trigger_desc TEXT, event_id INTEGER
        );
        CREATE TABLE change_request(
            id INTEGER PRIMARY KEY, chg_code TEXT, target_name TEXT, title TEXT
        );
        CREATE TABLE evolution_archive(
            id INTEGER PRIMARY KEY,
            loop_id INTEGER,
            proposal_id INTEGER,
            verdict TEXT,
            improvement_path TEXT,
            gain_value REAL,
            gain_unit TEXT,
            observation_start TEXT,
            observation_end TEXT,
            closed_at TEXT,
            rollback_at TEXT
        );
        CREATE TABLE run(
            id INTEGER PRIMARY KEY, run_code TEXT, adapter_name_snapshot TEXT, level TEXT,
            status TEXT, metric_total INTEGER, metric_done INTEGER, eta_seconds INTEGER, created_at TEXT
        );
        CREATE TABLE management_run_meta(run_id INTEGER, deleted_at TEXT);
        """
    )
    conn.execute("INSERT INTO event VALUES (1, 'EVT-1', 'fastgpt_company_insurance')")
    conn.execute("INSERT INTO evolution_loop VALUES (1, 'LOOP-1', 'L2', 'recall drop', 1)")
    conn.execute("INSERT INTO evolution_loop VALUES (2, 'LOOP-2', 'L2', 'recall drop 2', 1)")
    conn.execute("INSERT INTO change_request VALUES (10, 'CHG-1', 'retrieval', 'Tune top_k')")
    conn.execute("INSERT INTO change_request VALUES (11, 'CHG-2', 'retrieval', 'Tune threshold')")
    conn.execute(
        "INSERT INTO evolution_archive VALUES "
        "(1, 1, 10, 'gain_confirmed', 'retrieval.top_k', 3.5, 'pp', '2026-12-20T00:00:00Z', "
        "'2026-12-22T00:00:00Z', '2026-12-22T01:00:00Z', NULL)"
    )
    conn.execute(
        "INSERT INTO evolution_archive VALUES "
        "(2, 2, 11, 'falsified', 'retrieval.threshold', NULL, NULL, '2026-12-23T00:00:00Z', "
        "'2026-12-25T00:00:00Z', '2026-12-25T01:00:00Z', NULL)"
    )
    conn.commit()
    return conn


def test_evolution_archive_exposes_global_summary_scope_and_falsified_gain_note() -> None:
    svc = _ArchiveServiceStub(_make_archive_db())

    all_out = query_evolution_archive(svc, {})
    assert all_out["summary"]["scope"] == "global_unfiltered"
    assert "全局聚合" in all_out["summary"]["scope_note"]
    assert all_out["summary"]["closed"] == 2
    assert all_out["summary"]["falsified"] == 1
    assert all_out["summary"]["cumulative_gain_pp"] == 3.5

    by_verdict = {it["verdict_code"]: it for it in all_out["items"]}
    falsified_item = by_verdict["falsified"]
    assert falsified_item["gain_pp"] is None
    assert falsified_item["gain_unit"] is None
    assert falsified_item["gain_empty_reason"] == "falsified_no_valid_gain"
    assert "已证伪" in falsified_item["gain_note"]

    confirmed_item = by_verdict["gain_confirmed"]
    assert confirmed_item["gain_pp"] == 3.5
    assert confirmed_item["gain_empty_reason"] is None
    assert confirmed_item["gain_note"] is None

    # Filtering by record_type='falsified_archive' keeps summary strictly global
    filtered_out = query_evolution_archive(svc, {"record_type": "falsified_archive"})
    assert len(filtered_out["items"]) == 1
    assert filtered_out["items"][0]["verdict_code"] == "falsified"
    assert filtered_out["summary"]["scope"] == "global_unfiltered"
    assert filtered_out["summary"]["closed"] == 2
    assert filtered_out["summary"]["cumulative_gain_pp"] == 3.5


def test_formal_server_dynamic_dataset_source_and_trend_observation_flag(tmp_path: Path) -> None:
    fs = _load_formal_server()

    lbl_119 = fs._format_dataset_source_label("fastgpt_company_insurance", "QA-D1", 119)
    assert "119" in lbl_119 and "observation" in lbl_119 and "不出灯" in lbl_119

    lbl_460 = fs._format_dataset_source_label("fastgpt_company_insurance", "QA-D1", 460)
    assert "460" in lbl_460 and "达到样本出灯门槛" in lbl_460 and "observation" not in lbl_460

    lbl_other = fs._format_dataset_source_label("fastgpt", "QA-D1", 119)
    assert "LOCAL-2026-EXPANDED" in lbl_other

    # Build minimal shared_v13 DB with a 'trend' (observation) company run
    shared_db = tmp_path / "shared_v13.sqlite3"
    init_empty_v13_shared_db(shared_db)
    with closing(sqlite3.connect(str(shared_db))) as conn:
        conn.execute(
            "INSERT INTO system(id, system_code, name, created_at, updated_at) "
            "VALUES (1, 'fastgpt_company_insurance', 'Company KB', '2026-12-24T00:00:00Z', '2026-12-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO adapter(id, adapter_code, system_id, name, mode, endpoint, probes_available, "
            "created_at, updated_at) "
            "VALUES (1, 'fg_whitebox_company', 1, 'Company Adapter', 'whitebox', 'http://127.0.0.1:8093', "
            "'[\"retrieve\"]', '2026-12-24T00:00:00Z', '2026-12-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO run(id, run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot, "
            "level, trigger_mode, status, started_at, created_at) "
            "VALUES (1, '11dadfa2a1324bb387b3d7be9dad9dea', 1, 'fg_whitebox_company', "
            "'Company Adapter', 'T0', 'manual', 'completed', '2026-12-24T00:00:00Z', '2026-12-24T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO run_metric(run_id, metric_code, value, sample_size, status_light, caliber_json, computed_at) "
            "VALUES (1, 'recall_in_domain', 0.3473, 119, 'trend', '{}', '2026-12-24T00:05:00Z')"
        )
        conn.commit()

    agent_cfg = tmp_path / "agent.yaml"
    agent_cfg.write_text(
        "services:\n"
        "  target: fastgpt_company_insurance\n"
        "  adapter_id: fg_whitebox_company\n"
        "  track: PUBLIC\n"
        "  adapter_mode: whitebox\n"
        "  history:\n"
        f"    database_path: {shared_db.as_posix()}\n"
        "  probe:\n"
        "    base_url: ''\n"
        "  dataset:\n"
        "    base_url: ''\n",
        encoding="utf-8",
    )
    gov_db = tmp_path / "formal.sqlite"
    with closing(sqlite3.connect(str(gov_db))) as conn:
        conn.execute("CREATE TABLE dataset(dataset_code TEXT, is_current INTEGER)")
        conn.commit()

    env = fs.build_environment_payload(agent_cfg, gov_db)
    assert len(env["shared_runs"]) == 1
    run0 = env["shared_runs"][0]
    assert run0["run_code"] == "11dadfa2a1324bb387b3d7be9dad9dea"
    assert run0["observation_only"] is True
    assert run0["worst_light"] is None
    assert run0["lights"] == []
    assert run0["status_lights"] == ["trend"]
    assert "观测·不出灯" in run0["label"]


def test_evolution_html_contains_explicit_caliber_labels() -> None:
    html = (ROOT / "web" / "evolution.html").read_text(encoding="utf-8")
    assert "已证伪，按口径留空" in html
    assert "archive-summary-scope" in html
    assert "全局聚合口径" in html
    assert "观测态·n<200 不出灯" in html
