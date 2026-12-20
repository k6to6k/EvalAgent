from dataclasses import replace
from unittest.mock import Mock

import pytest

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.runner import run_batch
from openkb_eval.judge.calibration import AnchorCheck
from openkb_eval.metrics.result_policy import compare_results
from openkb_eval.report.center import derive, generate
from openkb_eval.report.export import render
from tests.unit.test_engine_runner import FakeProbes, example, fake_judge, synthetic_isolation_check


def anchor():
    return AnchorCheck(
        "anchors-1", {str(i): str(i % 2) for i in range(40)}, (1.0,) * 30, lambda k: str(int(k) % 2)
    )


def test_calibration_boundaries():
    a = anchor()
    assert not a.measure()["degraded"]
    short = replace(a, history=a.history[:29]).measure()
    assert short["drift"] is None and short["degraded"]
    assert replace(a, expected={"1": "x"}, predict=lambda k: "x").measure()["kappa"] is None
    failed = replace(a, predict=Mock(side_effect=ValueError("secret"))).measure()
    assert failed["failed_count"] == 40 and failed["degraded"] and "secret" not in str(failed)
    with pytest.raises(ValueError):
        replace(a, history=(float("nan"),) * 30).measure()
    for flipped, expected in [(6, 0.7), (8, 0.6), (10, 0.5)]:

        def labels(key, limit=flipped):
            return str((int(key) + int(int(key) < limit)) % 2)

        r = replace(a, history=(1 - flipped / 40,) * 30, predict=labels).measure()
        assert r["kappa"] == expected
        assert r["degraded"] == (expected < 0.7)


def test_anchor_drift_reaches_archived_results_and_reports(tmp_path):
    store = ResultStore(tmp_path / "db")
    plan = example()
    a = anchor()
    result = run_batch(
        plan,
        FakeProbes(),
        check_isolation=synthetic_isolation_check,
        judge_answer=fake_judge,
        trigger_level="T1",
        result_store=store,
        anchor_checks={"answer_correctness": replace(a, predict=lambda key: str(1 - int(key) % 2))},
    )
    row = next(r for r in result.results if r["metric_id"] == "answer_correctness")
    assert row["value"] is not None and row["status"] == "observation"
    assert row["record_kind"] == "diagnostic"
    assert not row["qualification"]["reportable"]
    assert row["provenance"]["calibration"]["recalibration_required"]
    assert "趋势断点" in compare_results(row, row)["reason"]
    for kind in ("R2", "R3", "R4"):
        d = generate(store, kind, result.batch_id)
        assert "置信度降级" in render(d, "markdown").decode()
        if kind == "R3":
            assert any(r["trend_break"] for r in d["trends"])
            with pytest.raises(ValueError, match="降级"):
                derive(store, d["id"], ["metric_rows/0"])
    forbidden = Mock(side_effect=AssertionError)
    run_batch(
        replace(plan, metrics=plan.metrics[:1]),
        FakeProbes(),
        trigger_level="T0",
        check_isolation=synthetic_isolation_check,
        anchor_checks={"recall_in_domain": replace(a, predict=forbidden)},
    )
    forbidden.assert_not_called()
