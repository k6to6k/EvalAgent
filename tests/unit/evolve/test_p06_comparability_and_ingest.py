"""P0-6: frozen QA bytes, gold/snapshot comparability and incident persistence."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from openkb_eval.evolve.fastgpt_comparability import (
    FASTGPT_QA_SHA256,
    FASTGPT_QA_VERSION,
    _rule_trigger,
    assess_fastgpt_run,
    assess_wiki_220_mismatch,
    formal_fastgpt_gate,
    verify_qa_freeze,
)
from openkb_eval.evolve.shared_review import perceive, review

ROOT = Path(__file__).resolve().parents[3]
QA = ROOT / "eval" / "datasets" / "LOCAL-2026-EXPANDED" / "qa.jsonl"
RULES = ROOT / "data" / "fastgpt_e2e" / "fastgpt_recall_rules.yaml"
FASTGPT_DB = Path(
    os.environ.get("OPENKB_EVAL_FASTGPT_HISTORY_DB", "").strip()
    or (ROOT / "data" / "fastgpt_e2e" / "shared_v13.sqlite3")
)
T0 = "aa319cc17e4d473a8caf24d9777b98bf"
T2 = "889b679fd0974f61b5f8901f70686910"
PERIOD1 = "4a53ec74bb144725a2dbde51f53c5685"

needs_history = pytest.mark.skipif(
    not FASTGPT_DB.is_file(), reason="FastGPT historical shared DB asset not present",
)


def test_qa_crlf_freeze_and_lf_rejection(tmp_path: Path) -> None:
    ok, reasons, info = verify_qa_freeze(QA)
    assert ok is True and reasons == []
    assert info["sha256"] == FASTGPT_QA_SHA256
    assert info["sha256_prefix"] == FASTGPT_QA_VERSION
    assert info["lines"] == 751 and info["crlf_lines"] == 751 and info["lf_only_lines"] == 0
    assert info["bytes"] == 485560 and info["bom"] is False

    lf = tmp_path / "qa.lf.jsonl"
    lf.write_bytes(QA.read_bytes().replace(b"\r\n", b"\n"))
    bad, bad_reasons, bad_info = verify_qa_freeze(lf)
    assert bad is False
    assert bad_info["sha256_prefix"] == "1058bd78a3c3872c"
    assert any("LF" in reason for reason in bad_reasons)

    mutated = tmp_path / "qa.mutated.jsonl"
    mutated.write_bytes(QA.read_bytes() + b"\n")
    bad2, _, _ = verify_qa_freeze(mutated)
    assert bad2 is False


def test_wiki_220_mismatch_and_21_item_control() -> None:
    result = assess_wiki_220_mismatch(ROOT)
    assert result["fastgpt_cases_d123"] == 660
    assert result["fastgpt_unique_gold_docs"] == 16
    assert result["wiki_cases"] == 21
    assert result["gold_doc_intersection"] == 0
    assert result["case_id_intersection"] == 0
    assert result["fastgpt_cases_mappable_to_wiki"] == 0
    assert result["wiki_21_cases_mapped_to_run4"] == 21


def test_sample_insufficient_never_triggers_rule() -> None:
    triggered = _rule_trigger(
        value=0.1, sample_size=199, threshold=0.9, min_sample_size=200,
        same_dataset_version=True,
    )
    assert triggered["sample_ok"] is False and triggered["triggered"] is False
    same = _rule_trigger(
        value=0.1, sample_size=220, threshold=0.9, min_sample_size=200,
        same_dataset_version=False,
    )
    assert same["triggered"] is False
    ok = _rule_trigger(
        value=0.1, sample_size=220, threshold=0.9, min_sample_size=200,
        same_dataset_version=True,
    )
    assert ok["triggered"] is True


@needs_history
def test_current_fastgpt_t0_t2_are_formal_comparable() -> None:
    for run_code in (T0, T2):
        report = assess_fastgpt_run(FASTGPT_DB, run_code)
        assert report.classification == "formal_comparable", report.reasons
        assert report.formal_scoring_eligible is True
        assert report.snapshot["corpus"] == "c6390efdbf7851de"
        assert report.snapshot["n_docs"] == 1613
        assert report.snapshot["n_chunks"] == 7198
        assert report.snapshot["unique_doc_keys"] == 1597
        assert report.snapshot["gold_docs_in_corpus"] == 16
        by_metric = {item["metric"]: item for item in report.metrics}
        expected = {
            "recall_in_domain": (68, 5, 4, 3, 65, True),
            "recall_cross_domain": (129, 5, 6, 6, 96, True),
            "recall_multi_hop": (188, 10, 6, 6, 137, False),
        }
        for code, (hits, k, uniq, found, chunk_hits, triggered) in expected.items():
            item = by_metric[code]
            assert item["ok"] is True, item.get("reasons")
            assert item["recomputed_hits"] == hits
            assert item["scoring_sum_hits"] == hits
            assert item["unique_gold_docs"] == uniq
            assert item["gold_docs_found_in_returns"] == found
            assert item["chunk_hits_topk"] == chunk_hits
            assert item["rule"]["triggered"] is triggered
            assert item["rule"]["sample_ok"] is True
        assert by_metric["recall_in_domain"]["gold_docs_missing_from_returns"] == ["38f487216a75491e"]
        assert by_metric["recall_in_domain"]["gold_chunks_not_observed"] == ["1f404c18c4dd4061"]
        assert "在语料快照中存在" in by_metric["recall_in_domain"]["note"]
        assert by_metric["recall_cross_domain"]["gold_chunks_not_observed"] == ["172c25f37a28ccf5"]
        assert any("同义改写" in warning for warning in report.warnings)


@needs_history
def test_earlier_period_is_diagnostic_only_not_formal() -> None:
    report = assess_fastgpt_run(FASTGPT_DB, PERIOD1)
    assert report.classification == "diagnostic_only", report.reasons
    assert report.formal_scoring_eligible is False
    assert report.snapshot["corpus"] == "22a2ed1f4b586d0b"
    assert report.snapshot["n_docs"] == 500 and report.snapshot["unique_doc_keys"] == 496
    assert any("受控增长" in reason for reason in report.reasons)
    allowed, _ = formal_fastgpt_gate(FASTGPT_DB, PERIOD1)
    assert allowed is False
    allowed_diag, _ = formal_fastgpt_gate(FASTGPT_DB, PERIOD1, allow_diagnostic=True)
    assert allowed_diag is True


def _copy_history(tmp_path: Path) -> Path:
    target = tmp_path / "shared_copy.sqlite3"
    target.parent.mkdir(parents=True, exist_ok=True)
    if FASTGPT_DB.is_file():
        shutil.copy2(FASTGPT_DB, target)
    return target


@needs_history
def test_wrong_qa_bytes_are_rejected_even_with_valid_db(tmp_path: Path) -> None:
    lf = tmp_path / "qa.lf.jsonl"
    lf.write_bytes(QA.read_bytes().replace(b"\r\n", b"\n"))
    report = assess_fastgpt_run(FASTGPT_DB, T0, qa_path=lf)
    assert report.classification == "incomparable"
    assert any("LF" in reason for reason in report.reasons)


@needs_history
def test_wrong_snapshot_chunk_ownership_and_target_rejected(tmp_path: Path) -> None:
    db = _copy_history(tmp_path)

    def mutate(sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(db)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    # Wrong snapshot fingerprint in one scope.
    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT id, caliber_json FROM run_metric WHERE run_id=29 AND metric_code='recall_in_domain'"
    ).fetchone()
    conn.close()
    caliber = json.loads(row[1])
    caliber["scopes"][0]["provenance"]["fingerprints"]["QA-D1"]["corpus"] = "deadbeefdeadbeef"
    mutate("UPDATE run_metric SET caliber_json=? WHERE id=?", (json.dumps(caliber), row[0]))
    wrong_snapshot = assess_fastgpt_run(db, T0)
    assert wrong_snapshot.classification == "incomparable"
    assert any("语料指纹" in reason for reason in wrong_snapshot.reasons)

    # Wrong chunk ownership: put a D1 gold chunk id under a foreign document.
    db2 = _copy_history(tmp_path / "ownership")
    conn = sqlite3.connect(db2)
    row = conn.execute(
        "SELECT caliber_json FROM run_metric WHERE run_id=29 AND metric_code='recall_in_domain'"
    ).fetchone()
    ref = json.loads(row[0])["scopes"][0]["evidence_refs"][0]
    ev = conn.execute("SELECT id, detail FROM evidence WHERE evidence_code=?", (ref,)).fetchone()
    detail = json.loads(ev[1])
    first_d1 = next(
        json.loads(line) for line in QA.read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line).get("dataset_id") == "QA-D1"
    )
    detail["response"]["chunks"][0]["chunk_id"] = first_d1["gold_chunk_ids"][0]
    detail["response"]["chunks"][0]["doc_id"] = "foreign-doc-000000"
    conn.execute("UPDATE evidence SET detail=? WHERE id=?", (json.dumps(detail), ev[0]))
    conn.commit()
    conn.close()
    ownership = assess_fastgpt_run(db2, T0)
    assert ownership.classification == "incomparable"
    assert any("归属" in reason or "非 gold 文档" in reason for reason in ownership.reasons)

    # Wrong target: the real Wiki anchor cannot be scored by the FastGPT batcher.
    wiki_db = ROOT / "data" / "wiki_e2e" / "shared_v13.sqlite3"
    wrong_target = assess_fastgpt_run(wiki_db, "668a0062a83e4ceebeb9e8a48de4e6bc")
    assert wrong_target.classification == "incomparable"
    assert any("不是 fastgpt" in reason for reason in wrong_target.reasons)


@needs_history
def test_real_perception_entry_persists_d1_d2_once_and_skips_d3(tmp_path: Path) -> None:
    shared = _copy_history(tmp_path)
    incident_db = tmp_path / "incidents.sqlite3"

    first = perceive(
        shared, T0, RULES, incident_db=incident_db,
        run_id="SHARED-FASTGPT-T0-TEST",
    )
    assert first["comparability"]["classification"] == "formal_comparable"
    assert first["incident_persisted"] is True
    incident = first["incident"]
    assert incident is not None
    assert set(incident["metric_ids"]) == {"recall_cross_domain", "recall_in_domain"}
    assert len(incident["rule_refs"]) == 2
    assert {ref.split("@")[0] for ref in incident["rule_refs"]} == {
        "FASTGPT-RECALL-IN-DOMAIN-BELOW-TARGET",
        "FASTGPT-RECALL-CROSS-DOMAIN-BELOW-TARGET",
    }
    assert "recall_multi_hop" not in incident["metric_ids"]

    def counts() -> tuple[int, int, int]:
        conn = sqlite3.connect(incident_db)
        try:
            return tuple(
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("incident", "incident_key", "incident_run")
            )
        finally:
            conn.close()

    after_first = counts()
    assert after_first == (1, 4, 1)
    # Same process re-submit is idempotent.
    again = perceive(shared, T0, RULES, incident_db=incident_db, run_id="SHARED-FASTGPT-T0-TEST")
    assert again["incident"]["incident_id"] == incident["incident_id"]
    assert counts() == after_first
    # A fresh process / new store instance reading the same DB does not create
    # duplicate incidents or keys either.
    from openkb_eval.evolve.incident_store_sqlite import SqliteIncidentStore

    with SqliteIncidentStore(incident_db) as store:
        got = store.get(incident["incident_id"])
        assert got is not None and set(got.metric_ids) == set(incident["metric_ids"])
    third = perceive(shared, T0, RULES, incident_db=incident_db, run_id="SHARED-FASTGPT-T0-TEST")
    assert third["incident"]["incident_id"] == incident["incident_id"]
    assert counts() == after_first
    # T2 replay of the same current snapshot is idempotent too (no new incident).
    t2 = perceive(shared, T2, RULES, incident_db=incident_db, run_id="SHARED-FASTGPT-T2-TEST")
    assert t2["incident"]["incident_id"] == incident["incident_id"]
    assert counts()[0] == 1


@needs_history
def test_review_preview_labels_and_perceive_blocks_incomparable(tmp_path: Path) -> None:
    shared = _copy_history(tmp_path)
    preview = review(shared, PERIOD1, RULES)
    assert preview["comparability"]["classification"] == "diagnostic_only"
    assert preview["incident_persisted"] is False
    # Preview on the current snapshot is formally comparable but never persists.
    current = review(shared, T0, RULES)
    assert current["comparability"]["classification"] == "formal_comparable"
    assert current["incident_persisted"] is False
    # Perceiving an earlier controlled-growth period is blocked by default.
    with pytest.raises(RuntimeError, match="可比性"):
        perceive(shared, PERIOD1, RULES, incident_db=tmp_path / "x.sqlite3")
    # LF QA bytes are not comparable -> incident persistence blocked.
    lf = tmp_path / "qa.lf.jsonl"
    lf.write_bytes(QA.read_bytes().replace(b"\r\n", b"\n"))
    with pytest.raises(RuntimeError, match="可比性"):
        perceive(shared, T0, RULES, incident_db=tmp_path / "y.sqlite3", qa_path=lf)
