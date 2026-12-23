"""T6 / P0-13: comparison_series semantics + real four-period trend preview."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from openkb_eval.evolve import corpus_trend as ct
from openkb_eval.evolve.shared_input import (
    ComparisonSeries, EffectiveTarget, SharedPoint, parse_comparison_series,
)

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT.parent / "openkb-eval_src" / "openkb-eval-main" / "openkb-eval-main"
REAL_SHARED = TOOL / "eval" / "agent_input" / "shared_v13.sqlite3"
REAL_MANIFEST = TOOL / "eval" / "agent_input" / "simulation_manifest.json"
RULES = ROOT / "config" / "rules" / "retrieval_weekly_review.yaml"
SERIES = {
    "series_id": "fastgpt-local-growth-202610", "policy": "controlled_corpus_drift",
    "version": 1, "corpus_axis": "snapshot_version",
    "metric_ids": ["recall_in_domain", "recall_cross_domain", "recall_multi_hop"],
}


def _series_obj(raw=None) -> ComparisonSeries | None:
    parsed, issue = parse_comparison_series(SERIES if raw is None else raw)
    assert issue is None
    return parsed


def _point(*, metric: str = "recall_in_domain", corpus: str = "c1", series: object = SERIES,
           dataset_version: str = "ed723a175597a21a", target: float = 0.9,
           track: str = "PUBLIC", target_id: str = "fastgpt", adapter: str = "fg_whitebox",
           dataset: str | None = "dataset-fp", dataset_id: str = "QA-D1",
           metric_versions: dict | None = None) -> SharedPoint:
    parsed = _series_obj(series) if series is not None else None
    issue = None
    if series is not None and parsed is None:
        parsed, issue = parse_comparison_series(series)
    fingerprints = {"QA-D1": {"corpus": corpus, "dataset": dataset}}
    return SharedPoint(
        run_code="RUN-X", task_id="task", diagnostic_id=None, diagnostic_origin=False,
        started_at=datetime(2026, 10, 5, tzinfo=timezone.utc),
        computed_at=datetime(2026, 10, 5, tzinfo=timezone.utc),
        metric_id=metric, metric_run_id="m", scope_key=f"{metric}:{dataset_id}",
        datasets=(dataset_id,), dataset_versions={dataset_id: dataset_version},
        track=track, question_source=None, unit="ratio", record_kind="formal",
        source_status="red", source_reason=None, status="ok", reason=None, value=0.5,
        sample={"valid_count": 220, "total_count": 220}, ci=(0.4, 0.6),
        metric_versions=metric_versions or {"registry_version": "reg-v1"},
        fingerprints=fingerprints,
        effective_target=EffectiveTarget(
            source="system", value=target, relation="gte", tolerance_pp=0.05,
            effective_from="2026-01-01T00:00:00Z", effective_to=None,
        ),
        comparison_issue=None, evidence_refs=("e1",), reportable=True,
        comparison_series=parsed, comparison_series_issue=issue,
        target_id=target_id, adapter_code=adapter,
    )


# ---------------------------------------------------------------- parse rules
@pytest.mark.parametrize("raw", [None, "x", {"series_id": ""}, {"series_id": "s", "policy": "other",
                          "version": 1, "corpus_axis": "snapshot_version", "metric_ids": ["recall_in_domain"]},
                          {**SERIES, "version": 2}, {**SERIES, "corpus_axis": "unknown_axis"},
                          {**SERIES, "metric_ids": []}, {**SERIES, "metric_ids": ["recall_in_domain", "recall_in_domain"]},
                          {**SERIES, "extra": 1}, {"series_id": "s", "policy": "controlled_corpus_drift",
                                                   "version": 1, "corpus_axis": "snapshot_version"}])
def test_invalid_series_declarations_are_rejected(raw) -> None:
    if raw is None:
        parsed, issue = parse_comparison_series(None)
        assert parsed is None and issue is None
        return
    parsed, issue = parse_comparison_series(raw)
    assert parsed is None and issue and "退回原始语料指纹严格比较" in issue


def test_valid_series_parses_and_sorts_whitelist() -> None:
    parsed, issue = parse_comparison_series({**SERIES, "metric_ids": ["recall_multi_hop", "recall_in_domain"]})
    assert issue is None and parsed is not None
    assert parsed.metric_ids == ("recall_in_domain", "recall_multi_hop")
    assert parsed.authorizes("recall_in_domain") and not parsed.authorizes("ndcg")


def test_upstream_declaration_intersects_local_three_recall_allowlist() -> None:
    raw = {**SERIES, "metric_ids": ["recall_in_domain", "recall_cross_domain", "recall_multi_hop", "ndcg"]}
    parsed, issue = parse_comparison_series(raw)
    assert issue is None and parsed is not None
    assert parsed.metric_ids == ("ndcg", "recall_cross_domain", "recall_in_domain", "recall_multi_hop")
    assert parsed.effective_metric_ids == ("recall_cross_domain", "recall_in_domain", "recall_multi_hop")
    assert parsed.out_of_scope_metric_ids == ("ndcg",)
    assert parsed.authorizes("recall_in_domain") is True
    assert parsed.authorizes("ndcg") is False
    a, b = _point(metric="recall_in_domain", corpus="a", series=raw), _point(metric="recall_in_domain", corpus="b", series=raw)
    assert a.comparison_key_kind == "controlled_corpus_drift" and a.comparison_key == b.comparison_key
    c, d = _point(metric="ndcg", corpus="a", series=raw), _point(metric="ndcg", corpus="b", series=raw)
    assert c.comparison_key_kind == "strict" and c.comparison_key != d.comparison_key
    assert c.comparison_series_authorized is False


def test_ndcg_only_declaration_never_authorizes_cross_corpus_comparison() -> None:
    raw = {**SERIES, "metric_ids": ["ndcg"]}
    parsed, issue = parse_comparison_series(raw)
    assert issue is None and parsed is not None
    assert parsed.effective_metric_ids == ()
    assert parsed.out_of_scope_metric_ids == ("ndcg",)
    assert parsed.as_dict() == {
        "series_id": SERIES["series_id"], "policy": SERIES["policy"], "version": SERIES["version"],
        "corpus_axis": SERIES["corpus_axis"], "metric_ids": ["ndcg"],
    }
    assert parsed.as_report_dict()["local_allowed_metric_ids"] == [
        "recall_cross_domain", "recall_in_domain", "recall_multi_hop",
    ]
    a, b = _point(metric="ndcg", corpus="a", series=raw), _point(metric="ndcg", corpus="b", series=raw)
    assert a.comparison_key != b.comparison_key
    assert a.comparison_key_kind == "strict"
    assert a.comparison_series_authorized is False


def test_eval_reply_declaration_draft_is_exact_contract_and_all_three_are_effective() -> None:
    # Exactly the JSON draft in the evaluation-side 2026-12-23 reply L133-L147.
    draft = {
        "series_id": "fastgpt-local-growth-202610",
        "policy": "controlled_corpus_drift",
        "version": 1,
        "corpus_axis": "snapshot_version",
        "metric_ids": ["recall_in_domain", "recall_cross_domain", "recall_multi_hop"],
    }
    built = ct.build_declaration()
    assert {k: v for k, v in built.items() if k != "metric_ids"} == {
        k: v for k, v in draft.items() if k != "metric_ids"
    }
    # Parser canonicalises metric_ids to sorted order; set equality is the contract.
    assert set(built["metric_ids"]) == set(draft["metric_ids"])
    parsed, issue = parse_comparison_series(draft)
    assert issue is None and parsed is not None
    assert parsed.effective_metric_ids == ("recall_cross_domain", "recall_in_domain", "recall_multi_hop")
    assert parsed.out_of_scope_metric_ids == ()
    for metric in draft["metric_ids"]:
        first = _point(metric=metric, corpus="a", series=draft)
        second = _point(metric=metric, corpus="b", series=draft)
        assert first.comparison_series_authorized is True
        assert first.comparison_key_kind == "controlled_corpus_drift"
        assert first.comparison_key == second.comparison_key


# ------------------------------------------------------- comparison_key rules
def test_controlled_series_allows_real_corpus_versions_to_differ() -> None:
    a, b = _point(corpus="22a2ed1f4b586d0b"), _point(corpus="c6390efdbf7851de")
    assert a.comparison_key == b.comparison_key
    assert a.comparison_key_kind == b.comparison_key_kind == "controlled_corpus_drift"


def test_missing_declaration_keeps_original_strict_behaviour() -> None:
    a, b = _point(corpus="22a2ed1f4b586d0b", series=None), _point(corpus="c6390efdbf7851de", series=None)
    assert a.comparison_key != b.comparison_key
    assert a.comparison_key_kind == "strict"


def test_mixed_series_or_wrong_metric_is_not_allowed_to_compare_across_corpus() -> None:
    a, b = _point(corpus="a"), _point(corpus="b", series={"series_id": "other", **{k: v for k, v in SERIES.items() if k != "series_id"}})
    assert a.comparison_key != b.comparison_key
    # ndcg is not in the whitelist, so even matching declarations stay strict.
    c, d = _point(metric="ndcg", corpus="a"), _point(metric="ndcg", corpus="b")
    assert c.comparison_key != d.comparison_key


@pytest.mark.parametrize("kwargs", [
    {"dataset_version": "different"}, {"target": 0.8}, {"track": "PRIVATE"},
    {"target_id": "other"}, {"adapter": "other"}, {"dataset": "different"},
    {"metric_versions": {"registry_version": "reg-v2"}},
])
def test_other_dimensions_remain_strict_under_controlled_series(kwargs) -> None:
    a = _point(corpus="a")
    b = _point(corpus="b", **kwargs)
    assert a.comparison_key != b.comparison_key


def test_missing_raw_corpus_or_dataset_fingerprint_is_never_masked_by_series() -> None:
    a, b = _point(corpus=None), _point(corpus="b")
    assert a.comparison_key != b.comparison_key
    c, d = _point(dataset=None, corpus="a"), _point(dataset=None, corpus="b")
    assert c.comparison_key != d.comparison_key


# --------------------------------------------------------------- pp/trend math
@pytest.mark.parametrize("values,want", [
    ([0.60, 0.50, 0.40], "down"), ([0.40, 0.50, 0.60], "up"),
    ([0.50, 0.50, 0.50], "flat"), ([0.40, 0.50, 0.40], "volatile"),
    ([0.40, 0.60, 0.70], "up"), ([0.50], "insufficient"), ([], "missing"),
])
def test_trend_classification_supports_all_directions(values, want) -> None:
    assert ct._classify_trend(values)["code"] == want


def test_pp_delta_uses_unrounded_ratios_then_half_up_rounding() -> None:
    out = ct._pp_delta(0.3090909090909091, 0.45454545454545453)
    assert out["display"] == "-14.55pp"
    assert out["unrounded"].startswith("-14.545454")
    assert ct._pp_delta(None, 0.5)["pp"] is None


def test_prepare_validation_copy_refuses_overwrite_and_keeps_source_untouched(tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    conn = sqlite3.connect(source)
    conn.execute("CREATE TABLE t(x)")
    conn.commit()
    conn.close()
    dest = tmp_path / "copy.sqlite3"
    dest.write_bytes(b"sentinel")
    with pytest.raises(ct.TrendInputError, match="拒绝覆盖"):
        ct.prepare_validation_copy(source, dest, anchors=["x"])


# ---------------------------------------------------------- real-data preview
@pytest.mark.skipif(not (REAL_SHARED.is_file() and REAL_MANIFEST.is_file()),
                    reason="real tool shared_v13.sqlite3 / simulation_manifest.json not provisioned (external read-only data)")
def test_real_four_period_preview_and_strict_counterexample(tmp_path: Path) -> None:
    source_sha = hashlib.sha256(REAL_SHARED.read_bytes()).hexdigest()
    anchors = ct.resolve_anchors(ct.load_manifest(REAL_MANIFEST))
    assert len(anchors) == 4
    copy = tmp_path / "shared.validation.sqlite3"
    prep = ct.prepare_validation_copy(REAL_SHARED, copy, anchors=anchors, overwrite=True)
    assert hashlib.sha256(REAL_SHARED.read_bytes()).hexdigest() == source_sha
    assert prep["rows_changed"] > 0 and prep["source_unchanged"] is True
    report = ct.build_trend_report(copy, REAL_MANIFEST, rules_path=RULES, anchors=anchors,
                                   declaration_origin="local_validation_supplement")
    strict = ct.build_trend_report(REAL_SHARED, REAL_MANIFEST, rules_path=RULES, anchors=anchors,
                                   declaration_origin="original_no_declaration")
    assert hashlib.sha256(REAL_SHARED.read_bytes()).hexdigest() == source_sha
    current = {m["metric_id"]: m for m in report["current"]["metrics"]}
    assert current["recall_in_domain"]["current"]["value_display"] == "0.3091"
    assert current["recall_in_domain"]["previous"]["value_display"] == "0.4545"
    assert current["recall_in_domain"]["first"]["value_display"] == "0.6818"
    assert current["recall_in_domain"]["rule_window"]["first"]["value_display"] == "0.6364"
    assert current["recall_cross_domain"]["current"]["value_display"] == "0.5864"
    assert current["recall_cross_domain"]["first"]["value_display"] == "0.7818"
    assert current["recall_multi_hop"]["current"]["value_display"] == "0.8545"
    assert {m["metric_id"]: m["state"] for m in report["current"]["metrics"]} == {
        "recall_in_domain": "candidate_matched", "recall_cross_domain": "candidate_matched",
        "recall_multi_hop": "candidate_matched",
    }
    assert report["incident_created"] is False and report["incident_persisted"] is False
    assert report["write_operations"] == 0 and report["review_pending"] is True
    assert report["state_matrix"]["recall_in_domain"] == {
        "1": "window_insufficient", "2": "window_insufficient",
        "3": "candidate_matched", "4": "candidate_matched",
    }
    assert report["state_matrix"]["recall_cross_domain"] == {
        "1": "window_insufficient", "2": "window_insufficient",
        "3": "window_insufficient", "4": "candidate_matched",
    }
    assert report["state_matrix"]["recall_multi_hop"] == {
        "1": "window_insufficient", "2": "window_insufficient",
        "3": "candidate_matched", "4": "candidate_matched",
    }
    assert {m["metric_id"]: m["state"] for m in strict["current"]["metrics"]} == {
        "recall_in_domain": "incomparable", "recall_cross_domain": "incomparable",
        "recall_multi_hop": "incomparable",
    }
    # Raw corpus fingerprints stay visible and distinct in both reports.
    for metric_id in current:
        fps = [
            next(x for x in window["metrics"] if x["metric_id"] == metric_id)["current"]["corpus_fingerprint"]
            for window in report["windows"]
        ]
        assert len(set(fps)) == 4
