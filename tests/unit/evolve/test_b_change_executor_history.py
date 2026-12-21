"""三类变更执行器（目标线/红队库/裁判）与统一路由的回归测试。

覆盖 :class:`StatefulChangeExecutor` 的公共语义：apply 真实落盘、rollback
残留归零、lookup 回执、漂移检测拒绝，以及 :class:`ChangeExecutorRouter` 的
按 ``target_component`` 路由。
"""

from __future__ import annotations

from contextlib import closing
import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from openkb_eval.agent_core.models import ChangeContent, ChangeProposal, ProposalType, RiskLevel
from openkb_eval.evolve.change_executor_router import ChangeExecutorRouter
from openkb_eval.evolve.judge_calibration_executor import JudgeCalibrationExecutor
from openkb_eval.evolve.metric_target_executor import MetricTargetExecutor
from openkb_eval.evolve.proposal_lifecycle import (
    ImplementationRequest, ProposalLifecycleError, RollbackRequest,
)
from openkb_eval.evolve.proposal_store import ProposalSubmission
from openkb_eval.evolve.redteam_library_executor import RedTeamLibraryExecutor


def _submission(
    proposal_type: ProposalType, target_component: str, before: dict, after: dict,
    target_id: str = "target",
) -> ProposalSubmission:
    proposal = ChangeProposal(
        proposal_id="CP-01", incident_ref="EVENT", attribution_ref="ATTR",
        proposal_type=proposal_type, target_component=target_component,
        change_content=ChangeContent(before=before, after=after),
        rationale="r", evidence_chain=["EV-01"], expected_gain="g",
        rollback_plan="restore", risk_level=RiskLevel.HIGH,
    )
    return ProposalSubmission(
        run_id="SIM", round=1, target_id=target_id, recipe_id="RECIPE",
        is_mock=False, proposal=proposal, evidence=(),
    )


def _apply(executor, target_id: str, component: str, sub: ProposalSubmission):
    request = ImplementationRequest("proposal:test", "req-1", "exec-1", target_id, component, False)
    executor.apply(request, sub)
    return request, executor.lookup_implementation(request)


def _rollback(executor, target_id: str, component: str, implementation) -> RollbackRequest:
    rollback_request = RollbackRequest(
        proposal_ref="proposal:test", request_id="rb-1",
        implementation_event_ref="proposal-event:impl",
        authorization_ref="auth-1", executor_id="exec-1",
        target_id=target_id, target_component=component, is_mock=False,
        before_version=implementation.after_version,
        restore_version=implementation.before_version,
    )
    receipt = executor.execute_rollback(rollback_request)
    assert receipt.status == "SUCCEEDED"
    assert executor.lookup_rollback(rollback_request) == receipt
    return rollback_request


# ---------------------------------------------------------------------------
# 目标线执行器（MetricTargetExecutor）
# ---------------------------------------------------------------------------

_METRIC_TARGET_SCHEMA = """
CREATE TABLE system (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    system_code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    operator TEXT NOT NULL DEFAULT 'operator',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE metric_target (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    metric_code TEXT NOT NULL,
    system_id INTEGER REFERENCES system(id) ON DELETE CASCADE,
    target_value REAL NOT NULL,
    target_relation TEXT NOT NULL DEFAULT 'gte',
    tolerance_pp REAL NOT NULL DEFAULT 0.05,
    baseline_ref REAL,
    baseline_note TEXT,
    effective_from TEXT NOT NULL,
    effective_to TEXT
);
"""


def _make_target_db(tmp_path: Path, target_value: float = 0.5) -> Path:
    """建一个含 system + metric_target 的最小共享库。"""
    db_path = tmp_path / "shared.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(_METRIC_TARGET_SCHEMA)
    conn.execute(
        "INSERT INTO system (system_code, name, created_at, updated_at) "
        "VALUES ('target', '被测系统', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO metric_target (metric_code, system_id, target_value, target_relation, "
        "tolerance_pp, effective_from) VALUES ('recall_multi_hop', 1, ?, 'gte', 0.05, "
        "'2026-01-01T00:00:00Z')",
        (target_value,),
    )
    conn.commit()
    conn.close()
    return db_path


def _active_target(db_path: Path, metric_code: str = "recall_multi_hop") -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM metric_target WHERE metric_code = ? AND effective_to IS NULL",
        (metric_code,),
    ).fetchone()
    conn.close()
    assert row is not None, "无当前生效目标线"
    return dict(row)


def test_metric_target_executor_apply_and_rollback(tmp_path: Path) -> None:
    db_path = _make_target_db(tmp_path, target_value=0.5)
    executor = MetricTargetExecutor(db_path, target_id="target", component="target")
    sub = _submission(
        ProposalType.RETRIEVAL_CONFIG, "target",
        before={"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.5},
        after={"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.6},
    )
    _, implementation = _apply(executor, "target", "target", sub)
    assert implementation.status == "APPLIED"
    active = _active_target(db_path)
    assert active["target_value"] == 0.6

    _rollback(executor, "target", "target", implementation)
    active = _active_target(db_path)
    assert active["target_value"] == 0.5  # 旧目标线恢复


def test_metric_target_executor_rejects_drift_and_no_change(tmp_path: Path) -> None:
    db_path = _make_target_db(tmp_path, target_value=0.5)
    executor = MetricTargetExecutor(db_path, target_id="target", component="target")

    # before 与当前生效目标线不符 → 漂移拒绝
    drift = _submission(
        ProposalType.RETRIEVAL_CONFIG, "target",
        before={"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.4},
        after={"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.6},
    )
    with pytest.raises(ProposalLifecycleError) as exc_info:
        executor.apply(
            ImplementationRequest("p", "r", "e", "target", "target", False), drift,
        )
    assert exc_info.value.error_code == "CONFIG_CHANGE_INVALID"

    # 未发生实际变化 → 拒绝
    same = _submission(
        ProposalType.RETRIEVAL_CONFIG, "target",
        before={"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.5},
        after={"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.5},
    )
    with pytest.raises(ProposalLifecycleError):
        executor.apply(
            ImplementationRequest("p", "r", "e", "target", "target", False), same,
        )


# ---------------------------------------------------------------------------
# 红队库执行器（RedTeamLibraryExecutor）
# ---------------------------------------------------------------------------


def test_redteam_library_executor_add_and_rollback(tmp_path: Path) -> None:
    dataset = tmp_path / "SEC-D1"
    dataset.mkdir()
    cases = dataset / "cases.jsonl"
    cases.write_text(
        json.dumps({"case_id": "c1", "dataset_id": "SEC-D1", "question": "q1"}) + "\n",
        encoding="utf-8",
    )
    executor = RedTeamLibraryExecutor(dataset, target_id="target", component="redteam")
    new_case = {"case_id": "c2", "dataset_id": "SEC-D1", "question": "q2"}
    sub = _submission(
        ProposalType.TARGET_DATA, "redteam",
        before={"case_id": "c2"}, after=new_case,
    )
    _, implementation = _apply(executor, "target", "redteam", sub)
    ids = [json.loads(line)["case_id"] for line in cases.read_text().splitlines() if line.strip()]
    assert ids == ["c1", "c2"]
    assert implementation.status == "APPLIED"
    _rollback(executor, "target", "redteam", implementation)
    ids = [json.loads(line)["case_id"] for line in cases.read_text().splitlines() if line.strip()]
    assert ids == ["c1"]  # 残留归零


# ---------------------------------------------------------------------------
# 裁判重校准执行器（JudgeCalibrationExecutor）
# ---------------------------------------------------------------------------


def test_judge_calibration_executor_apply_and_rollback(tmp_path: Path) -> None:
    calibration = tmp_path / "calibration.json"
    calibration.write_text(json.dumps({
        "judge_version": "v1", "prompt_version": "p1",
        "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
    }), encoding="utf-8")
    executor = JudgeCalibrationExecutor(calibration, target_id="target", component="judge")
    before = {"judge_version": "v1", "prompt_version": "p1",
              "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65}
    after = {"judge_version": "v2", "prompt_version": "p2",
             "canary_band": {"lower": 0.82, "upper": 1.0}, "iaa_kappa": 0.70}
    sub = _submission(ProposalType.PROMPT_CONFIG, "judge", before=before, after=after)
    _, implementation = _apply(executor, "target", "judge", sub)
    assert json.loads(calibration.read_text())["judge_version"] == "v2"
    assert implementation.status == "APPLIED"
    _rollback(executor, "target", "judge", implementation)
    assert json.loads(calibration.read_text())["judge_version"] == "v1"


# ---------------------------------------------------------------------------
# 路由分发
# ---------------------------------------------------------------------------


def test_router_routes_by_target_component(tmp_path: Path) -> None:
    db_path = _make_target_db(tmp_path, target_value=0.5)
    router = ChangeExecutorRouter()
    router.register(
        "target", MetricTargetExecutor(db_path, target_id="target", component="target"),
    )

    sub = _submission(
        ProposalType.RETRIEVAL_CONFIG, "target",
        before={"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.5},
        after={"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.6},
    )
    request, implementation = _apply(router, "target", "target", sub)
    assert implementation.status == "APPLIED"

    # 未注册组件应抛 CONFIG_EXECUTOR_MISSING
    unregistered = _submission(
        ProposalType.PROMPT_CONFIG, "judge",
        before={}, after={"judge_version": "v2"},
    )
    with pytest.raises(ProposalLifecycleError) as exc_info:
        router.apply(
            ImplementationRequest("p", "r", "e", "target", "judge", False), unregistered,
        )
    assert exc_info.value.error_code == "CONFIG_EXECUTOR_MISSING"


def _judge_fixture(tmp_path: Path):
    calibration = tmp_path / "calibration.json"
    calibration.write_text(json.dumps({
        "judge_version": "v1", "prompt_version": "p1",
        "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
    }), encoding="utf-8")
    executor = JudgeCalibrationExecutor(calibration, target_id="target", component="judge")
    before = {"judge_version": "v1", "prompt_version": "p1",
              "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65}
    after = {"judge_version": "v2", "prompt_version": "p2",
             "canary_band": {"lower": 0.82, "upper": 1.0}, "iaa_kappa": 0.70}
    sub = _submission(ProposalType.PROMPT_CONFIG, "judge", before=before, after=after)
    request = ImplementationRequest("proposal:test", "req-1", "exec-1", "target", "judge", False)
    return calibration, executor, before, after, sub, request


def test_pending_apply_with_written_target_completes_receipt_without_rewrite(tmp_path):
    from dataclasses import asdict
    from openkb_eval.evolve.change_executor import _digest, _encode

    calibration, executor, before, after, sub, request = _judge_fixture(tmp_path)
    before_digest, after_digest = executor.current_version(), _digest(after)
    original_write = executor.write_state
    writes = []

    def counted(state):
        writes.append(state["judge_version"])
        return original_write(state)

    executor.write_state = counted
    executor.write_state(after)  # target written, receipt not persisted
    with closing(executor._journal()) as db, db:
        db.execute(
            "INSERT INTO operation VALUES ('apply','proposal:test','req-1',?,?,?,?,NULL)",
            (_digest(asdict(request)), before_digest, after_digest, _encode(before)),
        )
    writes.clear()
    executor.apply(request, sub)
    receipt = executor.lookup_implementation(request)
    assert receipt is not None and receipt.status == "APPLIED"
    assert receipt.after_version == after_digest
    assert writes == []
    assert json.loads(calibration.read_text())["judge_version"] == "v2"


def test_rollback_rejects_damaged_snapshot_and_target_drift_without_write(tmp_path):
    calibration, executor, _before, _after, sub, request = _judge_fixture(tmp_path)
    _apply(executor, "target", "judge", sub)
    implementation = executor.lookup_implementation(request)
    rb = RollbackRequest(
        proposal_ref="proposal:test", request_id="rb-1",
        implementation_event_ref="proposal-event:impl", authorization_ref="auth-1",
        executor_id="exec-1", target_id="target", target_component="judge", is_mock=False,
        before_version=implementation.after_version, restore_version=implementation.before_version,
    )
    with closing(executor._journal()) as db, db:
        good = db.execute("SELECT restore_json FROM operation WHERE kind='apply'").fetchone()[0]
        db.execute("UPDATE operation SET restore_json=? WHERE kind='apply'",
                   (json.dumps({**json.loads(good), "judge_version": "v8"}),))
    with pytest.raises(ProposalLifecycleError) as exc:
        executor.execute_rollback(rb)
    assert exc.value.error_code == "CONFIG_SNAPSHOT_INVALID"
    assert json.loads(calibration.read_text())["judge_version"] == "v2"
    assert executor.lookup_rollback(rb) is None

    with closing(sqlite3.connect(str(executor._journal_path) + ".operations.sqlite3")) as db, db:
        db.execute("UPDATE operation SET restore_json=? WHERE kind='apply'", (good,))
    calibration.write_text(json.dumps({**json.loads(calibration.read_text()), "judge_version": "v9"}),
                           encoding="utf-8")
    with pytest.raises(ProposalLifecycleError) as drift:
        executor.execute_rollback(rb)
    assert drift.value.error_code == "CONFIG_ROLLBACK_DRIFT"
    assert json.loads(calibration.read_text())["judge_version"] == "v9"


def test_pending_rollback_after_target_restored_completes_receipt_without_rewrite(tmp_path):
    from dataclasses import asdict
    from openkb_eval.evolve.change_executor import _digest, _encode

    calibration, executor, before, _after, sub, request = _judge_fixture(tmp_path)
    _apply(executor, "target", "judge", sub)
    implementation = executor.lookup_implementation(request)
    rb = RollbackRequest(
        proposal_ref="proposal:test", request_id="rb-1",
        implementation_event_ref="proposal-event:impl", authorization_ref="auth-1",
        executor_id="exec-1", target_id="target", target_component="judge", is_mock=False,
        before_version=implementation.after_version, restore_version=implementation.before_version,
    )
    original_write = executor.write_state
    writes = []

    def counted(state):
        writes.append(state["judge_version"])
        return original_write(state)

    executor.write_state = counted
    executor.write_state(before)  # rollback target restored, receipt not committed
    with closing(executor._journal()) as db, db:
        db.execute(
            "INSERT INTO operation VALUES ('rollback','proposal:test','rb-1',?,?,?,?,NULL)",
            (_digest(asdict(rb)), rb.before_version, rb.restore_version, "null"),
        )
    writes.clear()
    receipt = executor.execute_rollback(rb)
    assert receipt.status == "SUCCEEDED"
    assert writes == []
    assert json.loads(calibration.read_text())["judge_version"] == "v1"


def test_recorded_receipt_validation_binds_payload_without_rewriting(tmp_path):
    from dataclasses import replace

    calibration, executor, before, _after, sub, request = _judge_fixture(tmp_path)
    _apply(executor, "target", "judge", sub)
    receipt = executor.lookup_implementation(request)
    assert receipt is not None
    target_before = calibration.read_bytes()
    journal_before = Path(str(calibration) + ".operations.sqlite3").read_bytes()
    executor.validate_recorded_implementation(request, sub, receipt)
    assert calibration.read_bytes() == target_before
    assert Path(str(calibration) + ".operations.sqlite3").read_bytes() == journal_before

    wrong_request = replace(request, request_id="other-request")
    with pytest.raises(ProposalLifecycleError) as wrong:
        executor.validate_recorded_implementation(wrong_request, sub, receipt)
    assert wrong.value.error_code == "RECOVERY_RECEIPT_BINDING_MISMATCH"

    changed = sub.model_copy(deep=True)
    changed.proposal.change_content.after["prompt_version"] = "p9"
    with pytest.raises(ProposalLifecycleError) as payload:
        executor.validate_recorded_implementation(request, changed, receipt)
    assert payload.value.error_code == "RECOVERY_RECEIPT_PAYLOAD_MISMATCH"
    assert calibration.read_bytes() == target_before

    calibration.write_text(json.dumps({**before, "judge_version": "v9"}), encoding="utf-8")
    with pytest.raises(ProposalLifecycleError) as drift:
        executor.validate_recorded_implementation(request, sub, receipt)
    assert drift.value.error_code == "RECOVERY_TARGET_DRIFT"


def test_recorded_receipt_validation_remains_available_for_metric_and_redteam(tmp_path):
    db_path = _make_target_db(tmp_path, target_value=0.5)
    metric = MetricTargetExecutor(db_path, target_id="target", component="target")
    metric_sub = _submission(
        ProposalType.RETRIEVAL_CONFIG, "target",
        before={"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.5},
        after={"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.6},
    )
    metric_request, metric_receipt = _apply(metric, "target", "target", metric_sub)
    metric.validate_recorded_implementation(metric_request, metric_sub, metric_receipt)

    dataset = tmp_path / "SEC-D1"
    dataset.mkdir()
    (dataset / "cases.jsonl").write_text(
        json.dumps({"case_id": "c1", "question": "old"}) + "\n", encoding="utf-8",
    )
    redteam = RedTeamLibraryExecutor(dataset, target_id="target", component="redteam")
    new_case = {"case_id": "c2", "question": "new"}
    redteam_sub = _submission(
        ProposalType.TARGET_DATA, "redteam", before={"case_id": "c2"}, after=new_case,
    )
    redteam_request, redteam_receipt = _apply(redteam, "target", "redteam", redteam_sub)
    redteam.validate_recorded_implementation(redteam_request, redteam_sub, redteam_receipt)

    changed = redteam_sub.model_copy(deep=True)
    changed.proposal.change_content.after["question"] = "tampered"
    with pytest.raises(ProposalLifecycleError) as mismatch:
        redteam.validate_recorded_implementation(redteam_request, changed, redteam_receipt)
    assert mismatch.value.error_code == "RECOVERY_RECEIPT_PAYLOAD_MISMATCH"
