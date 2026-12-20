"""三类变更执行器（目标线/红队库/裁判）与统一路由的回归测试。

覆盖 :class:`StatefulChangeExecutor` 的公共语义：apply 真实落盘、rollback
残留归零、lookup 回执、漂移检测拒绝，以及 :class:`ChangeExecutorRouter` 的
按 ``target_component`` 路由。
"""

from __future__ import annotations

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
from openkb_eval.evolve.retrieval_config_executor import RetrievalConfigExecutor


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


# ---------------------------------------------------------------------------
# 检索配置执行器（RetrievalConfigExecutor）
# ---------------------------------------------------------------------------

_RETRIEVAL_INITIAL = {
    "multi_hop_mode": "single_shot",
    "per_doc_dedup": False,
    "query_decomposition": False,
    "rerank_enabled": False,
    "retrieve_top_k": 5,
}


def _make_retrieval_config(tmp_path: Path) -> Path:
    config = tmp_path / "retrieval_config.json"
    config.write_text(json.dumps(_RETRIEVAL_INITIAL, ensure_ascii=False), encoding="utf-8")
    return config


def test_retrieval_config_executor_apply_and_rollback(tmp_path: Path) -> None:
    config = _make_retrieval_config(tmp_path)
    executor = RetrievalConfigExecutor(config, target_id="target", component="retrieval")
    after = {
        "multi_hop_mode": "iterative",
        "per_doc_dedup": True,
        "query_decomposition": True,
        "rerank_enabled": True,
        "retrieve_top_k": 20,
    }
    sub = _submission(ProposalType.RETRIEVAL_CONFIG, "retrieval", before=_RETRIEVAL_INITIAL, after=after)
    _, implementation = _apply(executor, "target", "retrieval", sub)
    assert implementation.status == "APPLIED"
    on_disk = json.loads(config.read_text(encoding="utf-8"))
    assert on_disk["per_doc_dedup"] is True
    assert on_disk["retrieve_top_k"] == 20

    _rollback(executor, "target", "retrieval", implementation)
    restored = json.loads(config.read_text(encoding="utf-8"))
    assert restored == _RETRIEVAL_INITIAL


def test_retrieval_config_executor_rejects_drift(tmp_path: Path) -> None:
    config = _make_retrieval_config(tmp_path)
    executor = RetrievalConfigExecutor(config, target_id="target", component="retrieval")
    drift = _submission(
        ProposalType.RETRIEVAL_CONFIG, "retrieval",
        before={"retrieve_top_k": 7},  # 与当前 5 不符 → 漂移
        after={"retrieve_top_k": 20},
    )
    with pytest.raises(ProposalLifecycleError) as exc_info:
        executor.apply(
            ImplementationRequest("p", "r", "e", "target", "retrieval", False), drift,
        )
    assert exc_info.value.error_code == "CONFIG_CHANGE_INVALID"


def test_retrieval_config_executor_rejects_unknown_key(tmp_path: Path) -> None:
    config = _make_retrieval_config(tmp_path)
    executor = RetrievalConfigExecutor(config, target_id="target", component="retrieval")
    bad = _submission(
        ProposalType.RETRIEVAL_CONFIG, "retrieval",
        before=_RETRIEVAL_INITIAL,
        after={"per_doc_dedup": True, "not_a_key": "x"},
    )
    with pytest.raises(ProposalLifecycleError) as exc_info:
        executor.apply(
            ImplementationRequest("p", "r", "e", "target", "retrieval", False), bad,
        )
    assert exc_info.value.error_code == "CONFIG_CHANGE_INVALID"
