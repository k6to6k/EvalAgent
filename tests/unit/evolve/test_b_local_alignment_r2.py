"""R2: new-tool history batches + controlled same-snapshot positive.

These tests require a read-only copy of the FastGPT shared history DB.  Point
OPENKB_EVAL_FASTGPT_HISTORY_DB at it (see tests/README_assets.md); tests skip
when the external asset is absent.  No production/absolute path is required.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from openkb_eval.evolve.fastgpt_comparability import (
    FASTGPT_QA_SHA256,
    assess_fastgpt_run,
)

ROOT = Path(__file__).resolve().parents[3]
QA = ROOT / "eval" / "datasets" / "LOCAL-2026-EXPANDED" / "qa.jsonl"
T0 = "aa319cc17e4d473a8caf24d9777b98bf"
T2 = "889b679fd0974f61b5f8901f70686910"
NEW_0010 = "59961b1b6a73447980c81b092b4156e4"
NEW_0013 = "5c0ed790f4ae45e5a243324551e66772"


def _history_db() -> Path:
    raw = os.environ.get("OPENKB_EVAL_FASTGPT_HISTORY_DB", "").strip()
    return Path(raw) if raw else ROOT / "data" / "fastgpt_e2e" / "shared_v13.sqlite3"


def _require_history() -> Path:
    path = _history_db()
    if not path.is_file():
        pytest.skip(
            "FastGPT history shared DB asset not present; "
            "set OPENKB_EVAL_FASTGPT_HISTORY_DB to a read-only copy"
        )
    return path


def _copy(tmp_path: Path, name: str = "shared.sqlite3") -> Path:
    dst = tmp_path / name
    shutil.copy2(_require_history(), dst)
    return dst


def test_fixed_history_hits_and_returned_coverage_are_not_admission_rules(tmp_path: Path) -> None:
    """NEW 0010/0013 have full evidence and changed hit counts/coverage.

    Their corpus snapshot is new and their target identity is unknown, so they
    must remain incomparable for formal scoring -- but the old expected
    hits(68/129/188) and returned-gold-count(3/6/6) constants must not be the
    reason.  This makes legitimate same-snapshot changes possible.
    """
    db = _copy(tmp_path)
    for run_code in (NEW_0010, NEW_0013):
        report = assess_fastgpt_run(db, run_code)
        assert report.classification == "incomparable"
        assert report.formal_scoring_eligible is False
        reasons = "\n".join(report.reasons)
        assert "不在四期已知快照中" in reasons
        assert "scope.tested_system=unknown" in reasons
        assert "命中数" not in reasons
        assert "返回中出现的 gold 文档数" not in reasons
        assert "未在返回中出现的 gold chunks" not in reasons
        by_metric = {item["metric"]: item for item in report.metrics}
        assert by_metric["recall_in_domain"]["recomputed_hits"] == 71
        assert by_metric["recall_cross_domain"]["recomputed_hits"] == 90
        assert by_metric["recall_multi_hop"]["recomputed_hits"] == 110
        assert by_metric["recall_cross_domain"]["gold_docs_found_in_returns"] == 4
        assert by_metric["recall_multi_hop"]["gold_docs_found_in_returns"] == 3


def test_same_snapshot_controlled_lower_hit_is_formal_and_recomputes(tmp_path: Path) -> None:
    """One D1 hit removed with matching scoring/aggregate evidence -> 67/220.

    Snapshot, target, adapter, QA bytes and every evidence link stay the same;
    the old fixed hit count (68) must no longer reject a valid same-snapshot
    decrease.
    """
    db = _copy(tmp_path)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        rid = conn.execute("SELECT id FROM run WHERE run_code=?", (T0,)).fetchone()[0]
        metric = conn.execute(
            "SELECT * FROM run_metric WHERE run_id=? AND metric_code='recall_in_domain'",
            (rid,),
        ).fetchone()
        scope = json.loads(metric["caliber_json"])["scopes"][0]
        scoring_row = conn.execute(
            "SELECT id, detail FROM evidence WHERE evidence_code=?",
            (scope["scoring_evidence_refs"][0],),
        ).fetchone()
        scoring = json.loads(scoring_row["detail"])
        cases = scoring["cases"]
        qa_rows = {
            str(row.get("case_id") or row.get("qid")): row
            for row in (json.loads(line) for line in QA.read_text(encoding="utf-8-sig").splitlines() if line.strip())
        }
        index = next(i for i, case in enumerate(cases) if float(case.get("value") or 0) > 0)
        case = cases[index]
        case_id = str(case["case_id"])
        gold_docs = set(qa_rows[case_id]["gold_doc_ids"])
        evidence_row = conn.execute(
            "SELECT id, detail FROM evidence WHERE evidence_code=?",
            (scope["evidence_refs"][index],),
        ).fetchone()
        evidence = json.loads(evidence_row["detail"])
        chunks = evidence["response"]["chunks"]
        replacement = next(ch for ch in chunks if str(ch.get("doc_id")) not in gold_docs)
        evidence["response"]["chunks"] = [
            dict(replacement) if str(ch.get("doc_id")) in gold_docs else ch
            for ch in chunks
        ]
        conn.execute(
            "UPDATE evidence SET detail=? WHERE id=?",
            (json.dumps(evidence, ensure_ascii=False), evidence_row["id"]),
        )
        case["value"] = 0.0
        case["hit_count"] = 0
        conn.execute(
            "UPDATE evidence SET detail=? WHERE id=?",
            (json.dumps(scoring, ensure_ascii=False), scoring_row["id"]),
        )
        conn.execute(
            "UPDATE run_metric SET value=? WHERE id=?",
            ((68 - 1) / 220.0, metric["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    report = assess_fastgpt_run(db, T0)
    assert report.classification == "formal_comparable", report.reasons
    assert report.formal_scoring_eligible is True
    assert report.anchors["source_run"] == T0
    assert report.anchors["corpus"] == "c6390efdbf7851de"
    by_metric = {item["metric"]: item for item in report.metrics}
    d1 = by_metric["recall_in_domain"]
    assert d1["ok"] is True
    assert d1["recomputed_hits"] == 67
    assert d1["scoring_sum_hits"] == 67
    assert d1["stored_value"] == pytest.approx(67 / 220.0)


def test_unknown_target_and_wrong_snapshot_never_formal(tmp_path: Path) -> None:
    db = _copy(tmp_path)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        rid = conn.execute("SELECT id FROM run WHERE run_code=?", (T0,)).fetchone()[0]
        for row in conn.execute(
            "SELECT id, caliber_json FROM run_metric WHERE run_id=? AND metric_code LIKE 'recall_%'",
            (rid,),
        ).fetchall():
            caliber = json.loads(row["caliber_json"])
            caliber["scopes"][0]["tested_system"] = "unknown"
            conn.execute(
                "UPDATE run_metric SET caliber_json=? WHERE id=?",
                (json.dumps(caliber, ensure_ascii=False), row["id"]),
            )
        conn.commit()
    finally:
        conn.close()
    report = assess_fastgpt_run(db, T0)
    assert report.classification == "incomparable"
    assert report.formal_scoring_eligible is False
    assert any("scope.tested_system=unknown" in reason for reason in report.reasons)
    assert report.anchors == {}


def test_qa_freeze_is_still_byte_identical() -> None:
    assert QA.is_file()
    import hashlib

    assert hashlib.sha256(QA.read_bytes()).hexdigest() == FASTGPT_QA_SHA256
