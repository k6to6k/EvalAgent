"""Focused unit tests for the P0-3 closeout RUN binding helpers.

End-to-end lifecycle and adversarial SQLite cases live in
``tests/integration/test_archive_closeout_alignment.py``.  This file pins the
pure locator parsing contract and the defensive multi-candidate branch that
normal schema (``run.run_code`` is UNIQUE) cannot produce without duplicating
the batch/run association.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_WORKTREE = Path(__file__).resolve().parents[3]
for _entry in (_WORKTREE / "src", _WORKTREE):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from openkb_eval.evolve.management.common import ApiError  # noqa: E402
from openkb_eval.evolve.management.service import ManagementService  # noqa: E402


def test_parse_report_store_ref_keeps_duplicate_params_for_strict_validation():
    parsed = ManagementService._parse_report_store_ref(
        "report-store://batch%2Fone/recall_in_domain?run=R1&task=T1",
    )
    assert parsed == ("batch/one", "recall_in_domain", ["R1"], ["T1"])
    assert ManagementService._parse_report_store_ref(
        "https://example.invalid/batch",
    ) is None
    duplicate = ManagementService._parse_report_store_ref(
        "report-store://B/m?run=R1&run=R2&task=T1&task=T2",
    )
    assert duplicate is not None
    assert duplicate[2] == ["R1", "R2"] and duplicate[3] == ["T1", "T2"]
    assert ManagementService._parse_report_store_ref("report-store://") is None
    assert ManagementService._parse_report_store_ref(None) is None


def test_run_codes_for_batch_only_reads_locator_run_params():
    """batch_id is never guessed back as a run_code by the locator parser."""
    batch = {
        "batch_id": "BATCH-SAME-AS-RUN",
        "metrics": [
            {"result_ref": "report-store://BATCH-SAME-AS-RUN/m?run=R1&task=T1"},
            {"result_ref": "report-store://BATCH-SAME-AS-RUN/m2?run=R1&task=T1"},
        ],
    }
    assert ManagementService._run_codes_for_batch(batch) == ["R1"]

    batch_without_run = {
        "batch_id": "BATCH-SAME-AS-RUN",
        "metrics": [{"result_ref": "report-store://BATCH-SAME-AS-RUN/m?task=T1"}],
    }
    assert ManagementService._run_codes_for_batch(batch_without_run) == []


class _StubService(ManagementService):
    """Service shell exposing only what ``_bind_observation_batch`` touches."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def _table_exists(self, name: str) -> bool:  # noqa: ARG002 - interface stub
        return True

    def _run_rows_by_code(self, run_code: str):
        self.calls.append(run_code)
        if run_code != "DUP-RUN":
            return []
        # Simulate a schema where UNIQUE(run_code) was lost: two completed,
        # same-adapter, non-original rows claim the same run code.
        return [
            {
                "id": 11, "run_code": "DUP-RUN", "adapter_id": 1,
                "status": "completed", "deleted_at": None,
            },
            {
                "id": 12, "run_code": "DUP-RUN", "adapter_id": 1,
                "status": "completed", "deleted_at": None,
            },
        ]


def test_binding_rejects_two_run_rows_with_identical_run_code():
    service = _StubService()
    event_row = {"id": 1, "adapter_id": 1, "run_id": 1}
    batch = {
        "batch_id": "BATCH-1",
        "task_id": "TASK-1",
        "metrics": [
            {
                "metric_id": "m",
                "result_ref": "report-store://BATCH-1/m?run=DUP-RUN&task=TASK-1",
            },
        ],
    }
    with pytest.raises(ApiError) as caught:
        ManagementService._bind_observation_batch(
            service, event_row, batch, cycle_id="cycle-1",
        )
    assert caught.value.code == 2041 and caught.value.http_status == 409
    assert "多个候选 RUN" in caught.value.message and "多候选" in caught.value.message
    # T4 additionally checks the batch id for a colliding projection; both
    # lookups are expected, while the duplicate RUN-code rejection is unchanged.
    assert service.calls == ["BATCH-1", "DUP-RUN"]
