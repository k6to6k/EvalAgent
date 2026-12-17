"""Atomicity, retry and frozen group mapping using the actual in-memory ledger."""

from __future__ import annotations

import copy
import sqlite3
from typing import Any

import pytest

from openkb_eval.datasets import ledger as lg
from openkb_eval.datasets.numbering_preview import CURRENT
from openkb_eval.datasets.release_group_simulation import (
    ReleaseGroupSimulation,
    simulate_release_group,
)


def batch(
    dataset: str, number: int = 1, *, version: str = "1.0.0", **changes: Any
) -> dict[str, Any]:
    batch_id = f"{dataset}-{version}"
    unit = lg.make_unit(dataset, number)
    return {
        "batch_id": batch_id,
        "state": "released",
        "dataset": dataset,
        "version": version,
        "units": [
            {"unit_id": unit.unit_id, "dataset": dataset, "content_sha256": unit.content_sha256}
        ],
        "review": lg.mock_review(batch_id),
        **changes,
    }


def group(*batches: dict[str, Any], release_id: str = "R1") -> dict[str, Any]:
    return {
        "release_id": release_id,
        "release_version": "2.0.0",
        "numbering_scheme": CURRENT,
        "batches": list(batches),
    }


def test_two_datasets_are_applied_as_one_group() -> None:
    result = simulate_release_group(
        {"quotas": {"QA-D1": 2, "QA-D2": 2}, "proposals": [group(batch("QA-D1"), batch("QA-D2"))]}
    )
    receipt = result["outcomes"][0]["receipt"]
    assert result["status"] == "passed"
    assert result["final_effective"] == {**dict.fromkeys(lg.DATASETS, 0), "QA-D1": 1, "QA-D2": 1}
    assert receipt["release_version"] == "2.0.0"
    assert [member["version"] for member in receipt["members"]] == ["1.0.0", "1.0.0"]
    assert result["formal_units_added"] == 0


def test_late_capacity_failure_rolls_back_first_dataset_and_header() -> None:
    experiment = ReleaseGroupSimulation({"QA-D1": 3, "QA-D2": 0}, [batch("QA-D1")])
    try:
        before = list(experiment.ledger._connection.iterdump())
        expand = batch("QA-D1", 2, version="1.1.0", previous_version="1.0.0", change_kind="expand")
        with pytest.raises(lg.QuotaExceeded):
            experiment.submit_group(group(expand, batch("QA-D2")))
        assert list(experiment.ledger._connection.iterdump()) == before
        assert experiment.ledger.current_version("QA-D1") == "1.0.0"
    finally:
        experiment.close()


def test_database_failure_rolls_back_all_component_tables() -> None:
    experiment = ReleaseGroupSimulation({"QA-D1": 3, "QA-D2": 3}, [])
    try:
        experiment.ledger._connection.execute(
            "CREATE TRIGGER fail_second BEFORE INSERT ON batch_units WHEN NEW.dataset = 'QA-D2' BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
        )
        before = list(experiment.ledger._connection.iterdump())
        with pytest.raises(sqlite3.IntegrityError):
            experiment.submit_group(group(batch("QA-D1"), batch("QA-D2")))
        assert list(experiment.ledger._connection.iterdump()) == before
        experiment.ledger._connection.execute("DROP TRIGGER fail_second")
        assert experiment.submit_group(group(batch("QA-D1"), batch("QA-D2")))["status"] == "applied"
    finally:
        experiment.close()


def test_replay_is_order_independent_and_receipt_matches() -> None:
    proposal = group(batch("QA-D1"), batch("QA-D2"))
    replay = {**proposal, "batches": list(reversed(proposal["batches"]))}
    result = simulate_release_group(
        {"quotas": {"QA-D1": 3, "QA-D2": 3}, "proposals": [proposal, replay]}
    )
    first, second = [outcome["receipt"] for outcome in result["outcomes"]]
    assert second["status"] == "duplicate"
    assert {**second, "status": first["status"]} == first
    assert result["outcomes"][1]["after_batches"] == 2


def test_same_release_id_cannot_change_publication_version() -> None:
    proposal = group(batch("QA-D1"))
    result = simulate_release_group(
        {"quotas": {"QA-D1": 3}, "proposals": [proposal, {**proposal, "release_version": "2.0.1"}]}
    )
    assert result["outcomes"][1]["receipt"]["status"] == "rejected"
    assert result["outcomes"][1]["before_groups"] == result["outcomes"][1]["after_groups"] == 1


def test_conflicting_child_and_invalid_replay_leave_state_intact() -> None:
    proposal = group(batch("QA-D1"))
    bad = copy.deepcopy(proposal)
    bad["batches"][0]["unit_count"] = 99
    result = simulate_release_group({"quotas": {"QA-D1": 3}, "proposals": [proposal, bad]})
    assert result["outcomes"][1]["receipt"]["status"] == "rejected"
    assert result["final_effective"] == {**dict.fromkeys(lg.DATASETS, 0), "QA-D1": 1}


@pytest.mark.parametrize(
    "change",
    [{"numbering_scheme": "auto"}, {"release_version": "v1"}, {"release_id": ""}, {"batches": []}],
)
def test_invalid_group_is_rejected(change: dict[str, Any]) -> None:
    result = simulate_release_group(
        {"quotas": {"QA-D1": 3}, "proposals": [{**group(batch("QA-D1")), **change}]}
    )
    assert result["status"] == "rejected"
    assert result["final_effective"] == dict.fromkeys(lg.DATASETS, 0)


def test_one_complete_version_per_dataset_in_simulation() -> None:
    result = simulate_release_group(
        {
            "quotas": {"QA-D1": 3},
            "proposals": [group(batch("QA-D1"), batch("QA-D1", 2, version="1.1.0"))],
        }
    )
    assert result["status"] == "rejected"


def test_mock_review_is_required() -> None:
    forged = batch("QA-D1", review={"verified": True, "strategy": "production/v1"})
    result = simulate_release_group({"quotas": {"QA-D1": 3}, "proposals": [group(forged)]})
    assert result["status"] == "rejected"
    with pytest.raises(ValueError, match="mock"):
        simulate_release_group({"mode": "official", "quotas": {}, "proposals": [group(forged)]})


def test_malformed_child_is_rejected_and_later_proposal_can_run() -> None:
    broken = group({**batch("QA-D1"), "units": 42})
    result = simulate_release_group(
        {"quotas": {"QA-D1": 3}, "proposals": [broken, group(batch("QA-D1"))]}
    )
    assert result["outcomes"][0]["receipt"]["status"] == "rejected"
    assert result["outcomes"][0]["after_batches"] == 0
    assert result["outcomes"][1]["receipt"]["status"] == "applied"


def test_same_release_id_changed_content_is_rejected() -> None:
    proposal = group(batch("QA-D1"))
    changed = copy.deepcopy(proposal)
    changed["batches"][0]["units"][0]["content_sha256"] = "f" * 64
    result = simulate_release_group({"quotas": {"QA-D1": 3}, "proposals": [proposal, changed]})
    assert result["outcomes"][1]["receipt"]["status"] == "rejected"
    assert result["outcomes"][1]["before"] == result["outcomes"][1]["after"]
