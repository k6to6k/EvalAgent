"""P0-2 Incident boundary contracts: replay, conflict, close/reopen, concurrency."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest

from openkb_eval.core.models import (
    Incident, IncidentStatus, MetricPoint, MetricWindowEntry, TriggerType,
)
from openkb_eval.evolve.incident_merge import IncidentMergeConflict
from openkb_eval.evolve.incident_store_sqlite import SqliteIncidentStore


def _incident(incident_id: str, *, target: str = "SYS-P02", value: float = .45,
              summary: str = "target miss", period: str = "2026-12-07") -> Incident:
    window = MetricWindowEntry(
        metric_id="recall", dataset_version="QA@v1", scope_key="recall:QA", metric_version="m1",
        batch_id="BATCH-1",
        points=[MetricPoint(
            period=period, value=value, sample_size=252, batch_id="BATCH-1",
            computed_at=datetime(2026, 12, 8, tzinfo=timezone.utc),
            ci_lower=.10, ci_upper=.50,
        )],
    )
    return Incident(
        incident_id=incident_id, target_id=target, trigger_type=TriggerType.METRIC_DROP,
        triggered_at=datetime(2026, 12, 8, tzinfo=timezone.utc), metric_ids=["recall"],
        metric_window=[window], dataset_versions=["QA@v1"], rule_refs=["R@1"],
        summary=summary, evidence_refs=["E1"], status=IncidentStatus.OPEN,
    )


def test_replay_conflict_is_atomic_and_does_not_create_partial_rows(tmp_path):
    db = tmp_path / "incidents.sqlite3"
    with SqliteIncidentStore(db) as store:
        first = store.resolve(_incident("INC-1"), keys=("k1", "k2"), run_id="RUN-1")
        assert first.disposition == "created"
        replay = store.resolve(_incident("INC-1"), keys=("k1", "k2"), run_id="RUN-1")
        assert replay.disposition == "replayed" and replay.incident.incident_id == "INC-1"
        with pytest.raises(IncidentMergeConflict, match="同一 run_id"):
            store.resolve(_incident("INC-1", summary="changed"), keys=("k1", "k2"), run_id="RUN-1")
        assert store.get("INC-1").summary == "target miss"
        assert store.run_ids("INC-1") == ("RUN-1",)


def test_same_business_key_merges_and_keeps_original_observation(tmp_path):
    db = tmp_path / "incidents.sqlite3"
    with SqliteIncidentStore(db) as store:
        created = store.resolve(_incident("INC-1"), keys=("k1",), run_id="RUN-1")
        merged = store.resolve(
            _incident("INC-2", value=.40, period="2026-12-14"),
            keys=("k1", "k-new"), run_id="RUN-2",
        )
        assert created.disposition == "created" and merged.disposition == "merged"
        assert merged.incident.incident_id == "INC-1"
        assert store.run_ids("INC-1") == ("RUN-1", "RUN-2")
        points = store.get("INC-1").metric_window[0].points
        assert [(point.period, point.value) for point in points] == [
            ("2026-12-07", .45), ("2026-12-14", .40),
        ]
        # Same-period conflicting observation must be rejected, not silently overwritten.
        with pytest.raises(IncidentMergeConflict, match="观察值冲突"):
            store.resolve(_incident("INC-3", value=.30), keys=("k1",), run_id="RUN-3")
        assert store.run_ids("INC-1") == ("RUN-1", "RUN-2")
        assert len(store.get("INC-1").metric_window[0].points) == 2
        # New key is owned by the same incident; old observation is still readable after restart.
    with SqliteIncidentStore(db) as reopened:
        assert reopened.get("INC-1").incident_id == "INC-1"
        assert reopened.run_ids("INC-1") == ("RUN-1", "RUN-2")


def test_closed_incident_releases_key_for_new_incident_and_keeps_history(tmp_path):
    db = tmp_path / "incidents.sqlite3"
    with SqliteIncidentStore(db) as store:
        created = store.resolve(_incident("INC-OLD"), keys=("k1",), run_id="RUN-OLD")
        assert created.disposition == "created"
        store.transition("INC-OLD", IncidentStatus.ASSIGNED, actor="ops")
        closed = store.transition("INC-OLD", IncidentStatus.CLOSED, actor="ops", reason="fixed")
        assert closed.status is IncidentStatus.CLOSED
        fresh = store.resolve(_incident("INC-NEW"), keys=("k1",), run_id="RUN-NEW")
        assert fresh.disposition == "created" and fresh.incident.incident_id == "INC-NEW"
        # Replaying the old run still resolves to the closed historical event, not the new one.
        old = store.resolve(_incident("INC-OLD"), keys=("k1",), run_id="RUN-OLD")
        assert old.disposition == "replayed" and old.incident.incident_id == "INC-OLD"
        assert old.incident.status is IncidentStatus.CLOSED
        assert store.get("INC-NEW").status is IncidentStatus.OPEN
        history = store.status_history("INC-OLD")
        assert [(e.from_status.value, e.to_status.value) for e in history] == [
            ("open", "assigned"), ("assigned", "closed"),
        ]


def test_concurrent_connections_create_once_and_merge_others(tmp_path):
    db = tmp_path / "incidents.sqlite3"
    workers = 6
    barrier = Barrier(workers)

    def submit(index: int) -> tuple[str, str]:
        barrier.wait(timeout=10)
        with SqliteIncidentStore(db) as store:
            result = store.resolve(
                _incident(f"INC-{index}"), keys=("business-key",), run_id=f"RUN-{index}",
            )
            return result.disposition, result.incident.incident_id

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(submit, range(workers)))
    assert sum(disposition == "created" for disposition, _ in outcomes) == 1
    assert {incident_id for _, incident_id in outcomes} == {outcomes[0][1]}
    assert {disposition for disposition, _ in outcomes} <= {"created", "merged"}
    with SqliteIncidentStore(db) as store:
        assert sorted(store.run_ids(outcomes[0][1])) == sorted(f"RUN-{i}" for i in range(workers))
