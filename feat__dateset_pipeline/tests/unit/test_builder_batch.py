"""批次状态与目录规则测试。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.batch import (
    BatchStateStore,
    BatchStatus,
    PipelineLayout,
    StageStatus,
    validate_batch_id,
)
from openkb_eval.datasets.builder.errors import BatchStateError
from openkb_eval.datasets.builder.io import read_json

NOW = datetime(2026, 10, 26, tzinfo=UTC)


def test_layout_contains_all_six_stage_directories(tmp_path: Path) -> None:
    layout = PipelineLayout(tmp_path / "data")
    layout.initialize()
    for name in ("corpus_pool", "candidates", "verified", "labeled", "releases", "quarantine"):
        assert (layout.data_root / name).is_dir()
    assert layout.s1_batch_dir("B-2026-10-26") == layout.data_root / "corpus_pool" / "B-2026-10-26"


@pytest.mark.parametrize("batch_id", ["B-2026-02-30", "../escape", "B-2026/10/26", "B-MM-DD"])
def test_invalid_batch_id_is_rejected(batch_id: str) -> None:
    with pytest.raises(BatchStateError):
        validate_batch_id(batch_id)


def test_state_history_and_stage_timestamps_are_recorded(tmp_path: Path) -> None:
    store = BatchStateStore(tmp_path)
    store.create("B-2026-10-26", "陈宇", NOW)
    store.start_s1("B-2026-10-26", "陈宇", NOW)
    record = store.complete_s1("B-2026-10-26", "陈宇", 10, NOW)
    assert record.status is BatchStatus.S1_COMPLETED
    assert [event.to_status for event in record.history] == [
        BatchStatus.CREATED,
        BatchStatus.S1_RUNNING,
        BatchStatus.S1_COMPLETED,
    ]
    assert record.stages["S1"].status is StageStatus.COMPLETED
    assert record.stages["S1"].item_count == 10
    assert record.stages["S2"].status is StageStatus.PENDING


def test_duplicate_batch_and_invalid_transition_do_not_overwrite(tmp_path: Path) -> None:
    store = BatchStateStore(tmp_path)
    store.create("B-2026-10-26", "陈宇", NOW)
    original = read_json(store.path)
    with pytest.raises(BatchStateError):
        store.create("B-2026-10-26", "陈宇", NOW)
    with pytest.raises(BatchStateError):
        store.complete_s1("B-2026-10-26", "陈宇", 10, NOW)
    assert read_json(store.path) == original


def test_failed_batch_keeps_machine_readable_reason(tmp_path: Path) -> None:
    store = BatchStateStore(tmp_path)
    store.create("B-2026-10-26", "陈宇", NOW)
    store.start_s1("B-2026-10-26", "陈宇", NOW)
    record = store.fail_s1("B-2026-10-26", "陈宇", "S1_PIPELINE_REJECTED", NOW)
    assert record.status is BatchStatus.S1_FAILED
    assert record.stages["S1"].failure_code == "S1_PIPELINE_REJECTED"
    with pytest.raises(BatchStateError):
        store.start_s1("B-2026-10-26", "陈宇", NOW)


def test_readback_failure_can_append_failure_after_completion(tmp_path: Path) -> None:
    store = BatchStateStore(tmp_path)
    store.create("B-2026-10-26", "陈宇", NOW)
    store.start_s1("B-2026-10-26", "陈宇", NOW)
    store.complete_s1("B-2026-10-26", "陈宇", 10, NOW)

    record = store.fail_s1("B-2026-10-26", "陈宇", "S1_READBACK_REJECTED", NOW)

    assert record.status is BatchStatus.S1_FAILED
    assert record.stages["S1"].status is StageStatus.FAILED
    assert record.stages["S1"].failure_code == "S1_READBACK_REJECTED"
    assert [event.to_status for event in record.history] == [
        BatchStatus.CREATED,
        BatchStatus.S1_RUNNING,
        BatchStatus.S1_COMPLETED,
        BatchStatus.S1_FAILED,
    ]


def test_completed_batch_cannot_fail_with_unrelated_reason(tmp_path: Path) -> None:
    store = BatchStateStore(tmp_path)
    store.create("B-2026-10-26", "陈宇", NOW)
    store.start_s1("B-2026-10-26", "陈宇", NOW)
    store.complete_s1("B-2026-10-26", "陈宇", 10, NOW)
    original = read_json(store.path)

    with pytest.raises(BatchStateError):
        store.fail_s1("B-2026-10-26", "陈宇", "S1_PIPELINE_REJECTED", NOW)

    assert read_json(store.path) == original


def test_missing_state_and_naive_time_are_rejected(tmp_path: Path) -> None:
    store = BatchStateStore(tmp_path)
    with pytest.raises(BatchStateError):
        store.start_s1("B-2026-10-26", "陈宇", NOW)
    store.create("B-2026-10-26", "陈宇", NOW)
    with pytest.raises(BatchStateError):
        store.start_s1("B-2026-10-26", "陈宇", datetime(2026, 10, 26))
