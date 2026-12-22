"""Lease, idempotency and restart tests for the report-store retest provider.

These tests are local and offline.  The real ``metrics_run_adapter.py``
subprocess is replaced with a deterministic fixture that writes the same
report-store schema the real runner writes; they prove the provider's
claim/lease protocol and nothing about a real evaluation.  Real-chain
acceptance is tracked separately (see the P0-4 handoff directory).

Scenarios covered:

* many threads and many real OS processes submitting/looking up the same
  request execute the runner exactly once;
* a live lease (kept fresh by the owner heartbeat) is never stolen, while a
  stale ``running`` lease is taken over;
* a completed artifact on disk always wins over ``pending``/``running``/
  ``unknown``/``failed``/missing ledger state, without re-running;
* timeout (``unknown``) and runner failure are recoverable and bounded by
  ``max_attempts``; after the cap no further runner execution happens;
* a late owner fenced by a takeover cannot overwrite the newer owner's row;
* the same request id bound to different parameters is rejected before any
  runner execution.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from contextlib import closing
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from openkb_eval.agent_core.models import DatasetRef
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider
from openkb_eval.evolve.rollback_retest import build_retest_coordinator
from openkb_eval.evolve.verification_metric import (
    RetestBinding,
    VerificationCycle,
    VerificationRequest,
    VerificationScope,
)

TARGET = "s4_candidates"
ADAPTER = "httpjson"
QA = "QA-D1"
METRIC = "recall_in_domain"
BASELINE_RUN = "RUN-20261220-0001"
BASELINE_BATCH = "88c8c30811634344944808f049644989"
BEFORE = "sha256:before"
RETEST_RUN = "RUN-20261221-0001"
RETEST_BATCH = "new-batch-000000000000000000000001"
WORKTREE = Path(__file__).resolve().parents[3]


# --------------------------------------------------------------------- fixtures


def _write_report_store(
    path: Path, *, version: str, run_id: str = RETEST_RUN, batch_id: str = RETEST_BATCH,
    value: float = 0.8492, finished_at: str | None = None, status: str = "completed",
    record_kind: str = "formal", reportable: bool = True,
) -> None:
    finished_at = finished_at or utcnow().isoformat()
    result = {
        "metric_id": METRIC, "metric_run_id": f"{METRIC}:{QA}", "task_id": TARGET,
        "adapter_id": ADAPTER, "tested_system": TARGET, "track": "PRIVATE",
        "value": value, "unit": "ratio", "status": "red" if value < 0.9 else "observation",
        "reason": None, "diagnostic_id": None, "record_kind": record_kind,
        "confidence_interval": {"lower": value - 0.01, "upper": value + 0.01},
        "sample": {"valid_count": 252, "total_count": 252},
        "coverage": {"complete": True, "selected_count": 252},
        "qualification": {"reportable": reportable, "reason": None},
        "datasets": [{"dataset_id": QA, "version": version, "sampling_strategy": "all",
                      "selected_count": 252}],
        "provenance": {"registry_version": "registry-v1", "scoring_version": "policy-v1",
                       "trigger_level": "T2", "material_origin": None,
                       "system_version": BEFORE},
    }
    payload = {
        "batch_id": batch_id,
        "scope": {"task_id": TARGET, "adapter_id": ADAPTER, "tested_system": TARGET, "track": "PRIVATE"},
        "status": status, "finished_at": finished_at, "results": [result],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(__import__("sqlite3").connect(path)) as conn:
        conn.execute("CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL)")
        conn.execute("CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
        conn.execute("INSERT INTO eval_batches VALUES (?,?,?)", (batch_id, TARGET, json.dumps(payload)))
        conn.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (batch_id, run_id))
        conn.commit()


def _scope(version: str) -> VerificationScope:
    return VerificationScope(
        target_id=TARGET, adapter_id=ADAPTER, track="PRIVATE",
        datasets=(DatasetRef(dataset_id=QA, dataset_version=version),), sampling_ref="all",
    )


def _request(version: str, *, request_id: str = "retest:concurrency-one") -> VerificationRequest:
    now = utcnow()
    return VerificationRequest(
        binding=RetestBinding(
            proposal_ref="proposal:W3", cycle_id="rollback:receipt-1", request_id=request_id,
        ),
        cycle=VerificationCycle(
            cycle_id="rollback:receipt-1",
            starts_at=now - timedelta(seconds=5), ends_at=now + timedelta(hours=1),
        ),
        requested_at=now, scope=_scope(version), system_version=BEFORE,
        source_task_id=BASELINE_RUN, source_batch_id=BASELINE_BATCH,
        metric_versions={METRIC: "registry-v1:policy-v1"}, is_mock=False,
    )


class _Env:
    def __init__(self, root: Path) -> None:
        (root / "scripts").mkdir(exist_ok=True)
        (root / "adapter.yaml").write_text("name: fixture\n", encoding="utf-8")
        (root / "scripts" / "metrics_run_adapter.py").write_text(
            "# fixture runner placeholder\n", encoding="utf-8",
        )
        self.qa = root / "qa.jsonl"
        self.qa.write_text('{"case_id":"c1"}\n', encoding="utf-8")
        self.version = sha256(self.qa.read_bytes()).hexdigest()[:16]
        self.root = root
        self.baseline = root / "baseline.db"
        _write_report_store(
            self.baseline, version=self.version, run_id=BASELINE_RUN,
            batch_id=BASELINE_BATCH, value=0.8492, finished_at="2026-12-20T11:07:15+00:00",
        )
        self.retests_dir = root / "retests"
        self.ledger = self.retests_dir / "retest_ledger.sqlite3"

    def build(self, **overrides) -> ReportStoreRetestProvider:
        options = dict(
            baseline_store=self.baseline, baseline_task_id=BASELINE_RUN,
            baseline_batch_id=BASELINE_BATCH, baseline_system_version=BEFORE,
            current_version=lambda: BEFORE, dependency_root=self.root,
            adapter_config=self.root / "adapter.yaml", base_url="http://127.0.0.1:18999",
            qa_path=self.qa, dataset_id=QA, dataset_version=self.version, target_id=TARGET,
            adapter_id=ADAPTER, track="PRIVATE", metric_ids=[METRIC],
            retests_dir=self.retests_dir, prefix=TARGET,
            lease_seconds=2.0, wait_seconds=10.0, poll_interval_s=0.02, max_attempts=3,
        )
        options.update(overrides)
        return ReportStoreRetestProvider(**options)


@pytest.fixture
def env(tmp_path: Path) -> _Env:
    return _Env(tmp_path)


def _append(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


class _RunnerProbe:
    """Deterministic stand-in runner that records every invocation."""

    def __init__(
        self, log: Path, *, version: str, delay: float = 0.0, mode: str = "complete",
        run_id: str = RETEST_RUN, batch_id: str = RETEST_BATCH,
    ) -> None:
        self.log = log
        self.version = version
        self.delay = delay
        self.mode = mode
        self.run_id = run_id
        self.batch_id = batch_id
        self.lock = threading.Lock()
        self.calls = 0

    def _write(self, out_dir: Path) -> None:
        _write_report_store(
            out_dir / "report_store.db", version=self.version,
            run_id=self.run_id, batch_id=self.batch_id,
        )

    def __call__(self, out_dir: Path) -> None:
        with self.lock:
            self.calls += 1
            call = self.calls
        _append(self.log, f"pid={os.getpid()} thread={threading.get_ident()} call={call}\n")
        if self.delay:
            time.sleep(self.delay)
        if self.mode == "complete":
            self._write(out_dir)
        elif self.mode == "timeout_no_artifact":
            raise TimeoutError("simulated runner timeout before commit")
        elif self.mode == "timeout_after_complete":
            self._write(out_dir)
            raise TimeoutError("simulated timeout after runner commit")
        elif self.mode == "fail":
            raise ProposalLifecycleError("METRIC_SUBMISSION_REJECTED", "simulated runner failure")
        elif self.mode == "complete_then_fail":
            self._write(out_dir)
            raise ProposalLifecycleError("METRIC_SUBMISSION_REJECTED", "simulated post-write failure")
        elif self.mode == "sequence":
            # Used by timeout-recovery: first call times out before writing,
            # later calls complete normally.
            if call == 1:
                raise TimeoutError("first attempt timed out")
            self._write(out_dir)
        else:  # pragma: no cover - guard against silent test typos
            raise AssertionError(f"unknown runner mode: {self.mode}")

    def count(self) -> int:
        if not self.log.exists():
            return 0
        return len([line for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()])


def _ledger_row(provider: ReportStoreRetestProvider, request_id: str):
    with closing(provider._connect()) as conn:
        return conn.execute(
            "SELECT * FROM retest_requests WHERE request_id = ?", (request_id,),
        ).fetchone()


def _seed_row(
    provider: ReportStoreRetestProvider, request: VerificationRequest, *,
    status: str, attempts: int = 0, lease_owner: str | None = None,
    lease_expires_at: float | None = None, run_id: str | None = None,
    batch_id: str | None = None,
) -> None:
    now = utcnow().isoformat()
    with closing(provider._connect()) as conn, conn:
        conn.execute(
            "INSERT INTO retest_requests(request_id, fingerprint, task_id, request_json, status, "
            "out_dir, run_id, batch_id, created_at, updated_at, attempts, lease_owner, "
            "lease_expires_at, started_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (request.binding.request_id, provider._fingerprint(request),
             provider._task_id(request.binding.request_id), request.model_dump_json(), status,
             str(provider._out_dir(request.binding.request_id)), run_id, batch_id,
             now, now, attempts, lease_owner, lease_expires_at, now),
        )


# ------------------------------------------------------------- thread concurrency


def test_concurrent_submit_and_lookup_execute_runner_once(env: _Env) -> None:
    """Eight racing threads, short lease + heartbeat: one runner execution."""
    log = env.root / "invocations.log"
    probe = _RunnerProbe(log, version=env.version, delay=1.6)
    # lease 1.0s < runner 1.6s: without the owner heartbeat waiters would see
    # the lease expire mid-run and could launch a second runner.
    build = lambda: env.build(lease_seconds=1.0, wait_seconds=15.0)  # noqa: E731
    req = _request(env.version, request_id="retest:concurrent-threads")
    barrier = threading.Barrier(8)
    results: dict[int, tuple[str, object]] = {}
    errors: list[tuple[int, BaseException]] = []

    def worker(index: int) -> None:
        provider = build()
        provider._run_metrics_runner = probe  # type: ignore[method-assign]
        try:
            barrier.wait(timeout=10)
            if index % 2 == 0:
                results[index] = ("submit", provider.submit(req))
            else:
                results[index] = ("lookup", provider.lookup(req))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            errors.append((index, exc))

    threads = [threading.Thread(target=worker, args=(index,), daemon=True) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors
    assert all(not thread.is_alive() for thread in threads)
    assert len(results) == 8

    assert probe.count() == 1
    assert probe.calls == 1
    task_id = env.build()._task_id(req.binding.request_id)
    for kind, value in results.values():
        if kind == "submit":
            assert value == task_id
        else:
            assert value is not None
            assert value.task_id == task_id and value.batch_id == RETEST_BATCH

    row = _ledger_row(env.build(), req.binding.request_id)
    assert row is not None
    assert row["status"] == "completed"
    assert row["attempts"] == 1
    assert (row["run_id"], row["batch_id"]) == (RETEST_RUN, RETEST_BATCH)
    assert row["lease_owner"] is None and row["lease_expires_at"] is None

    # Later replays never execute again.
    replay = env.build()
    replay._run_metrics_runner = probe  # type: ignore[method-assign]
    assert replay.submit(req) == task_id
    assert replay.lookup(req).batch_id == RETEST_BATCH
    assert probe.count() == 1


def test_live_lease_is_respected_and_completed_artifact_wins(env: _Env) -> None:
    owner = env.build(lease_seconds=30.0, wait_seconds=0.0)
    req = _request(env.version, request_id="retest:live-lease")
    lease = owner._claim(req)
    assert lease.owner is not None and lease.row["status"] == "running"
    assert lease.row["attempts"] == 1

    log = env.root / "invocations.log"
    probe = _RunnerProbe(log, version=env.version)
    waiter = env.build(lease_seconds=30.0, wait_seconds=0.15)
    waiter._run_metrics_runner = probe  # type: ignore[method-assign]

    # A live lease must never be stolen, even by a short-waiting caller.
    assert waiter.lookup(req) is None
    assert waiter.submit(req) == owner._task_id(req.binding.request_id)
    assert probe.count() == 0
    row = _ledger_row(waiter, req.binding.request_id)
    assert row["status"] == "running" and row["attempts"] == 1
    assert row["lease_owner"] == lease.owner

    # The owner commits its artifact; a concurrent recovery prefers the
    # completed artifact and clears the lease without ever running the runner.
    _write_report_store(
        owner._out_dir(req.binding.request_id) / "report_store.db", version=env.version,
    )
    batch = waiter.lookup(req)
    assert batch is not None and batch.batch_id == RETEST_BATCH
    assert probe.count() == 0
    row = _ledger_row(waiter, req.binding.request_id)
    assert row["status"] == "completed" and row["attempts"] == 1
    assert row["lease_owner"] is None and row["lease_expires_at"] is None
    assert (row["run_id"], row["batch_id"]) == (RETEST_RUN, RETEST_BATCH)

    # The fenced late owner finishing with the same artifact is idempotent.
    finished = owner._finish(lease, run_id=RETEST_RUN, batch_id=RETEST_BATCH)
    assert finished is not None and finished["status"] == "completed"
    assert probe.count() == 0


def test_stale_running_lease_is_taken_over_once(env: _Env) -> None:
    req = _request(env.version, request_id="retest:stale-lease")
    seeder = env.build()
    _seed_row(
        seeder, req, status="running", attempts=1, lease_owner="dead-process:1",
        lease_expires_at=time.time() - 10.0,
    )
    log = env.root / "invocations.log"
    probe = _RunnerProbe(log, version=env.version, delay=0.4)
    build = lambda: env.build(lease_seconds=2.0, wait_seconds=15.0)  # noqa: E731
    barrier = threading.Barrier(4)
    results: dict[int, tuple[str, object]] = {}
    errors: list[tuple[int, BaseException]] = []

    def worker(index: int) -> None:
        provider = build()
        provider._run_metrics_runner = probe  # type: ignore[method-assign]
        try:
            barrier.wait(timeout=10)
            if index % 2 == 0:
                results[index] = ("submit", provider.submit(req))
            else:
                results[index] = ("lookup", provider.lookup(req))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            errors.append((index, exc))

    threads = [threading.Thread(target=worker, args=(index,), daemon=True) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors

    assert probe.count() == 1
    row = _ledger_row(env.build(), req.binding.request_id)
    assert row["status"] == "completed"
    # attempts=1 was the dead owner; exactly one takeover attempt followed.
    assert row["attempts"] == 2
    assert row["lease_owner"] is None and row["lease_expires_at"] is None
    assert (row["run_id"], row["batch_id"]) == (RETEST_RUN, RETEST_BATCH)
    for kind, value in results.values():
        if kind == "lookup":
            assert value is not None and value.batch_id == RETEST_BATCH
        else:
            assert value == env.build()._task_id(req.binding.request_id)


# ---------------------------------------------------------- completion-first


@pytest.mark.parametrize(
    ("status", "attempts", "live_lease"),
    [
        ("pending", 0, False),
        ("unknown", 1, False),
        ("failed", 3, False),  # exhausted attempts, yet the artifact exists
        ("running", 1, False),  # stale running lease
        ("running", 1, True),  # live lease, yet the artifact was already committed
        ("missing", 0, False),
    ],
)
def test_completed_artifact_wins_over_nonterminal_ledger_state(
    env: _Env, status: str, attempts: int, live_lease: bool,
) -> None:
    req = _request(env.version, request_id=f"retest:artifact-{status}-{attempts}-{live_lease}")
    seeder = env.build()
    out_dir = seeder._out_dir(req.binding.request_id)
    _write_report_store(out_dir / "report_store.db", version=env.version)
    if status != "missing":
        _seed_row(
            seeder, req, status=status, attempts=attempts,
            lease_owner="other:owner" if status == "running" else None,
            lease_expires_at=(
                time.time() + (60.0 if live_lease else -10.0) if status == "running" else None
            ),
        )
    log = env.root / "invocations.log"
    probe = _RunnerProbe(log, version=env.version)
    provider = env.build(lease_seconds=30.0, wait_seconds=0.5)
    provider._run_metrics_runner = probe  # type: ignore[method-assign]
    batch = provider.lookup(req)
    assert batch is not None and batch.batch_id == RETEST_BATCH
    assert probe.count() == 0
    row = _ledger_row(provider, req.binding.request_id)
    assert row["status"] == "completed"
    assert (row["run_id"], row["batch_id"]) == (RETEST_RUN, RETEST_BATCH)
    assert row["lease_owner"] is None and row["lease_expires_at"] is None
    expected_attempts = 1 if status == "running" else attempts
    assert row["attempts"] == expected_attempts
    assert provider.submit(req) == provider._task_id(req.binding.request_id)
    assert probe.count() == 0


# ----------------------------------------------------- unknown / failed / retry


def test_timeout_marks_unknown_and_next_lookup_recovers_once(env: _Env) -> None:
    req = _request(env.version, request_id="retest:timeout-recover")
    log = env.root / "invocations.log"
    probe = _RunnerProbe(log, version=env.version, mode="sequence")
    provider = env.build(lease_seconds=2.0, wait_seconds=5.0)
    provider._run_metrics_runner = probe  # type: ignore[method-assign]

    with pytest.raises(TimeoutError):
        provider.submit(req)
    row = _ledger_row(provider, req.binding.request_id)
    assert row["status"] == "unknown" and row["attempts"] == 1
    assert row["lease_owner"] is None and row["lease_expires_at"] is None
    assert row["error"] == "runner timeout"

    batch = provider.lookup(req)
    assert batch is not None and batch.batch_id == RETEST_BATCH
    row = _ledger_row(provider, req.binding.request_id)
    assert row["status"] == "completed" and row["attempts"] == 2
    assert probe.count() == 2

    assert provider.submit(req) == provider._task_id(req.binding.request_id)
    assert provider.lookup(req).batch_id == RETEST_BATCH
    assert probe.count() == 2


def test_timeout_after_runner_commit_recovers_artifact_without_rerun(env: _Env) -> None:
    req = _request(env.version, request_id="retest:timeout-after-commit")
    log = env.root / "invocations.log"
    probe = _RunnerProbe(log, version=env.version, mode="timeout_after_complete")
    provider = env.build(lease_seconds=2.0, wait_seconds=5.0)
    provider._run_metrics_runner = probe  # type: ignore[method-assign]

    with pytest.raises(TimeoutError):
        provider.submit(req)
    assert probe.count() == 1
    row = _ledger_row(provider, req.binding.request_id)
    assert row["status"] == "unknown" and row["attempts"] == 1

    batch = provider.lookup(req)
    assert batch is not None and batch.batch_id == RETEST_BATCH
    assert probe.count() == 1
    row = _ledger_row(provider, req.binding.request_id)
    assert row["status"] == "completed" and row["attempts"] == 1
    assert (row["run_id"], row["batch_id"]) == (RETEST_RUN, RETEST_BATCH)


def test_runner_failure_before_commit_is_bounded_by_max_attempts(env: _Env) -> None:
    req = _request(env.version, request_id="retest:bounded-failure")
    log = env.root / "invocations.log"
    probe = _RunnerProbe(log, version=env.version, mode="fail")
    provider = env.build(lease_seconds=2.0, wait_seconds=5.0, max_attempts=2)
    provider._run_metrics_runner = probe  # type: ignore[method-assign]

    with pytest.raises(ProposalLifecycleError, match="simulated runner failure"):
        provider.submit(req)
    row = _ledger_row(provider, req.binding.request_id)
    assert row["status"] == "failed" and row["attempts"] == 1
    assert row["lease_owner"] is None and row["lease_expires_at"] is None

    with pytest.raises(ProposalLifecycleError, match="simulated runner failure"):
        provider.lookup(req)
    assert probe.count() == 2
    row = _ledger_row(provider, req.binding.request_id)
    assert row["status"] == "failed" and row["attempts"] == 2

    # Attempts are now exhausted: no further execution, regardless of caller
    # or a now-healthy runner.
    probe.mode = "complete"
    for call in (provider.lookup, provider.submit, provider.lookup, provider.submit):
        with pytest.raises(ProposalLifecycleError, match="最大尝试次数"):
            call(req)
    assert probe.count() == 2
    row = _ledger_row(provider, req.binding.request_id)
    assert row["attempts"] == 2 and row["status"] == "failed"


def test_runner_nonzero_exit_with_completed_artifact_is_recovered_not_rerun(env: _Env) -> None:
    """A failed exit code must not discard a real completed batch on disk."""
    req = _request(env.version, request_id="retest:complete-then-fail")
    log = env.root / "invocations.log"
    probe = _RunnerProbe(log, version=env.version, mode="complete_then_fail")
    provider = env.build(lease_seconds=2.0, wait_seconds=5.0, max_attempts=1)
    provider._run_metrics_runner = probe  # type: ignore[method-assign]

    with pytest.raises(ProposalLifecycleError, match="post-write failure"):
        provider.submit(req)
    assert probe.count() == 1
    row = _ledger_row(provider, req.binding.request_id)
    # The attempt failed (attempts exhausted) but the completed artifact is
    # authoritative and must be recovered without running again.
    assert row["status"] == "failed" and row["attempts"] == 1

    batch = provider.lookup(req)
    assert batch is not None and batch.batch_id == RETEST_BATCH
    assert probe.count() == 1
    row = _ledger_row(provider, req.binding.request_id)
    assert row["status"] == "completed" and row["attempts"] == 1
    assert provider.submit(req) == provider._task_id(req.binding.request_id)
    assert probe.count() == 1


# ------------------------------------------------------------ fencing / conflict


def test_late_owner_cannot_overwrite_newer_lease_result(env: _Env) -> None:
    req = _request(env.version, request_id="retest:fencing")
    provider = env.build(lease_seconds=0.5, wait_seconds=0.0)
    first = provider._claim(req)
    assert first.owner is not None
    # Simulate a pause longer than the lease, then a takeover by another owner.
    with closing(provider._connect()) as conn, conn:
        conn.execute(
            "UPDATE retest_requests SET lease_expires_at = ? WHERE request_id = ?",
            (time.time() - 1.0, req.binding.request_id),
        )
    second = provider._claim(req)
    assert second.owner is not None and second.owner != first.owner
    assert second.row["attempts"] == 2

    # The newer owner finishes with its own real artifacts.
    other_run = "RUN-20261221-0002"
    other_batch = "new-batch-000000000000000000000002"
    _write_report_store(
        provider._out_dir(req.binding.request_id) / "report_store.db", version=env.version,
        run_id=other_run, batch_id=other_batch,
    )
    finished = provider._finish(second, run_id=other_run, batch_id=other_batch)
    assert finished is not None and finished["status"] == "completed"

    # The fenced first owner finishing late with its stale run/batch must not
    # clobber the row: the conditional UPDATE rejects it and the discrepancy is
    # surfaced instead of being silently recorded as the newer result.
    with pytest.raises(ProposalLifecycleError, match="RUN/批次不一致"):
        provider._finish(first, run_id=RETEST_RUN, batch_id=RETEST_BATCH)
    assert provider._release(first, status="failed", error="late") is False
    row = _ledger_row(provider, req.binding.request_id)
    assert row["status"] == "completed"
    assert (row["run_id"], row["batch_id"]) == (other_run, other_batch)
    assert row["lease_owner"] is None
    batch = provider.lookup(req)
    assert batch is not None and batch.batch_id == other_batch


def test_same_request_id_with_different_parameters_is_rejected_before_running(env: _Env) -> None:
    req = _request(env.version, request_id="retest:conflict")
    log = env.root / "invocations.log"
    probe = _RunnerProbe(log, version=env.version)
    provider = env.build(lease_seconds=2.0, wait_seconds=0.0)
    provider._run_metrics_runner = probe  # type: ignore[method-assign]
    task_id = provider.submit(req)
    assert probe.count() == 1

    changed = req.model_copy(update={"requested_at": req.requested_at + timedelta(seconds=1)})
    with pytest.raises(ProposalLifecycleError, match="同一复测请求标识已绑定其他参数"):
        provider.submit(changed)
    with pytest.raises(ProposalLifecycleError, match="同一复测请求标识已绑定其他参数"):
        provider.lookup(changed)
    assert probe.count() == 1
    row = _ledger_row(provider, req.binding.request_id)
    assert row["status"] == "completed" and row["task_id"] == task_id
    assert row["attempts"] == 1


def test_lookup_with_foreign_task_id_is_rejected_before_any_execution(env: _Env) -> None:
    req = _request(env.version, request_id="retest:foreign-task")
    log = env.root / "invocations.log"
    probe = _RunnerProbe(log, version=env.version)
    provider = env.build(lease_seconds=2.0, wait_seconds=0.0)
    provider._run_metrics_runner = probe  # type: ignore[method-assign]

    wrong = req.model_copy(update={"task_id": "RETEST-" + "0" * 20})
    with pytest.raises(ProposalLifecycleError, match="任务标识与提供器账本不一致"):
        provider.submit(wrong)
    with pytest.raises(ProposalLifecycleError, match="任务标识与提供器账本不一致"):
        provider.lookup(wrong)
    # Rejected before claim/insert: no runner, no ledger row with a bogus task.
    assert probe.count() == 0
    assert _ledger_row(provider, req.binding.request_id) is None

    batch = provider.lookup(req)
    assert batch is not None and batch.task_id == provider._task_id(req.binding.request_id)
    assert probe.count() == 1


# ------------------------------------------------------ real multi-process race


_WORKER_SOURCE = r'''
import json
import os
import sqlite3
import sys
import time
import traceback
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

WORKTREE = Path(sys.argv[1])
CONFIG = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
REQUEST_JSON = sys.argv[3]
MODE = sys.argv[4]
READY = Path(sys.argv[5])
GO = Path(sys.argv[6])
LOG = Path(sys.argv[7])
SLEEP_S = float(sys.argv[8])
RUN_ID = sys.argv[9]
BATCH_ID = sys.argv[10]

sys.path.insert(0, str(WORKTREE / "src"))
from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider
from openkb_eval.evolve.verification_metric import VerificationRequest

REQUEST = VerificationRequest.model_validate_json(Path(REQUEST_JSON).read_text(encoding="utf-8"))


def append(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def write_report_store(path, *, version):
    finished_at = datetime.now(timezone.utc).isoformat()
    dataset = REQUEST.scope.datasets[0]
    result = {
        "metric_id": "recall_in_domain", "metric_run_id": "recall_in_domain:QA-D1",
        "task_id": "s4_candidates", "adapter_id": "httpjson", "tested_system": "s4_candidates",
        "track": "PRIVATE", "value": 0.8492, "unit": "ratio", "status": "red",
        "reason": None, "diagnostic_id": None, "record_kind": "formal",
        "confidence_interval": {"lower": 0.8392, "upper": 0.8592},
        "sample": {"valid_count": 252, "total_count": 252},
        "coverage": {"complete": True, "selected_count": 252},
        "qualification": {"reportable": True, "reason": None},
        "datasets": [{"dataset_id": dataset.dataset_id, "version": dataset.dataset_version,
                      "sampling_strategy": "all", "selected_count": 252}],
        "provenance": {"registry_version": "registry-v1", "scoring_version": "policy-v1",
                       "trigger_level": "T2", "material_origin": None,
                       "system_version": REQUEST.system_version},
    }
    payload = {
        "batch_id": BATCH_ID,
        "scope": {"task_id": "s4_candidates", "adapter_id": "httpjson",
                  "tested_system": "s4_candidates", "track": "PRIVATE"},
        "status": "completed", "finished_at": finished_at, "results": [result],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL)")
        conn.execute("CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
        conn.execute("INSERT INTO eval_batches VALUES (?,?,?)", (BATCH_ID, "s4_candidates", json.dumps(payload)))
        conn.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (BATCH_ID, RUN_ID))
        conn.commit()


provider = ReportStoreRetestProvider(
    baseline_store=CONFIG["baseline_store"],
    baseline_task_id=CONFIG["baseline_task_id"],
    baseline_batch_id=CONFIG["baseline_batch_id"],
    baseline_system_version=CONFIG["baseline_system_version"],
    current_version=lambda: CONFIG["current_version"],
    dependency_root=CONFIG["dependency_root"],
    adapter_config=CONFIG["adapter_config"],
    base_url=CONFIG["base_url"],
    qa_path=CONFIG["qa_path"],
    dataset_id=CONFIG["dataset_id"],
    dataset_version=CONFIG["dataset_version"],
    target_id=CONFIG["target_id"],
    adapter_id=CONFIG["adapter_id"],
    track=CONFIG["track"],
    metric_ids=CONFIG["metric_ids"],
    retests_dir=CONFIG["retests_dir"],
    prefix=CONFIG["prefix"],
    lease_seconds=CONFIG["lease_seconds"],
    wait_seconds=CONFIG["wait_seconds"],
    poll_interval_s=CONFIG["poll_interval_s"],
    max_attempts=CONFIG["max_attempts"],
)


def fake_runner(out_dir):
    append(LOG, "pid=%s t=%.6f\n" % (os.getpid(), time.time()))
    time.sleep(SLEEP_S)
    write_report_store(out_dir / "report_store.db", version=REQUEST.system_version)


provider._run_metrics_runner = fake_runner


def main():
    READY.write_text("%s %s" % (MODE, os.getpid()), encoding="utf-8")
    deadline = time.time() + 30
    while not GO.exists():
        if time.time() > deadline:
            raise SystemExit("start barrier timeout")
        time.sleep(0.002)
    if MODE == "submit":
        task_id = provider.submit(REQUEST)
        out = {"mode": MODE, "pid": os.getpid(), "task_id": task_id, "batch_id": None}
    else:
        batch = provider.lookup(REQUEST)
        out = {"mode": MODE, "pid": os.getpid(),
               "task_id": batch.task_id if batch is not None else None,
               "batch_id": batch.batch_id if batch is not None else None}
    print(json.dumps(out, ensure_ascii=False))


try:
    main()
except BaseException:
    traceback.print_exc()
    raise SystemExit(1)
'''


def _write_worker(tmp_path: Path) -> Path:
    worker = tmp_path / "retest_worker.py"
    worker.write_text(_WORKER_SOURCE, encoding="utf-8")
    return worker


def _worker_config(env: _Env, **overrides) -> dict:
    config = {
        "baseline_store": str(env.baseline), "baseline_task_id": BASELINE_RUN,
        "baseline_batch_id": BASELINE_BATCH, "baseline_system_version": BEFORE,
        "current_version": BEFORE, "dependency_root": str(env.root),
        "adapter_config": str(env.root / "adapter.yaml"), "base_url": "http://127.0.0.1:18999",
        "qa_path": str(env.qa), "dataset_id": QA, "dataset_version": env.version,
        "target_id": TARGET, "adapter_id": ADAPTER, "track": "PRIVATE",
        "metric_ids": [METRIC], "retests_dir": str(env.retests_dir), "prefix": TARGET,
        "lease_seconds": 2.0, "wait_seconds": 25.0, "poll_interval_s": 0.02,
        "max_attempts": 3,
    }
    config.update(overrides)
    return config


def _run_workers(
    env: _Env, *, request: VerificationRequest, modes: list[str], sleep_s: float = 0.8,
    run_id: str = RETEST_RUN, batch_id: str = RETEST_BATCH, config_overrides: dict | None = None,
) -> list[dict]:
    worker = _write_worker(env.root)
    config_path = env.root / "worker_config.json"
    config_path.write_text(json.dumps(_worker_config(env, **(config_overrides or {}))), encoding="utf-8")
    request_path = env.root / "worker_request.json"
    request_path.write_text(request.model_dump_json(), encoding="utf-8")
    invocation_log = env.root / "mp_invocations.log"
    go = env.root / "go.flag"
    processes: list[tuple[subprocess.Popen, Path]] = []
    for index, mode in enumerate(modes):
        ready = env.root / f"ready-{index}.flag"
        command = [
            sys.executable, "-B", str(worker), str(WORKTREE), str(config_path),
            str(request_path), mode, str(ready), str(go), str(invocation_log),
            str(sleep_s), run_id, batch_id,
        ]
        processes.append((subprocess.Popen(
            command, cwd=str(WORKTREE), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=_worker_env(),
        ), ready))
    deadline = time.monotonic() + 30
    for _, ready in processes:
        while not ready.exists():
            if time.monotonic() > deadline:
                for process, _ in processes:
                    process.kill()
                raise AssertionError("worker did not reach the start barrier")
            time.sleep(0.01)
    go.write_text("go", encoding="utf-8")
    outputs: list[dict] = []
    errors: list[str] = []
    for process, _ in processes:
        stdout, stderr = process.communicate(timeout=60)
        if process.returncode != 0:
            errors.append(f"rc={process.returncode}\nstdout={stdout}\nstderr={stderr}")
            continue
        lines = [line for line in stdout.splitlines() if line.strip()]
        outputs.append(json.loads(lines[-1]))
    assert not errors, "\n".join(errors)
    return outputs


def _worker_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env.pop("PYTHONPATH", None)
    return env


def test_multiprocess_concurrent_claims_execute_runner_once(env: _Env) -> None:
    req = _request(env.version, request_id="retest:multiprocess-concurrent")
    outputs = _run_workers(
        env, request=req, modes=["submit", "lookup", "submit", "lookup", "lookup"],
    )
    assert len(outputs) == 5
    assert len({item["pid"] for item in outputs}) == 5  # real distinct OS processes
    task_id = env.build()._task_id(req.binding.request_id)
    for item in outputs:
        assert item["task_id"] == task_id
        if item["mode"] == "lookup":
            assert item["batch_id"] == RETEST_BATCH

    invocation_log = env.root / "mp_invocations.log"
    lines = [line for line in invocation_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1, lines
    row = _ledger_row(env.build(), req.binding.request_id)
    assert row["status"] == "completed"
    assert row["attempts"] == 1
    assert (row["run_id"], row["batch_id"]) == (RETEST_RUN, RETEST_BATCH)
    assert row["lease_owner"] is None and row["lease_expires_at"] is None

    # Replay in the parent process must not create another runner execution.
    replay = env.build()
    replay._run_metrics_runner = _RunnerProbe(invocation_log, version=env.version)
    assert replay.submit(req) == task_id
    assert replay.lookup(req).batch_id == RETEST_BATCH
    assert len(invocation_log.read_text(encoding="utf-8").splitlines()) == 1


def test_multiprocess_stale_lease_takeover_executes_once(env: _Env) -> None:
    req = _request(env.version, request_id="retest:multiprocess-stale")
    seeder = env.build()
    _seed_row(
        seeder, req, status="running", attempts=1, lease_owner="dead-host:999",
        lease_expires_at=time.time() - 30.0,
    )
    outputs = _run_workers(env, request=req, modes=["submit", "lookup", "lookup"])
    assert len(outputs) == 3 and len({item["pid"] for item in outputs}) == 3
    task_id = env.build()._task_id(req.binding.request_id)
    for item in outputs:
        assert item["task_id"] == task_id
        if item["mode"] == "lookup":
            assert item["batch_id"] == RETEST_BATCH
    lines = [
        line for line in (env.root / "mp_invocations.log").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1, lines
    row = _ledger_row(env.build(), req.binding.request_id)
    assert row["status"] == "completed" and row["attempts"] == 2
    assert row["lease_owner"] is None and row["lease_expires_at"] is None


def test_build_report_store_coordinator_wires_lease_settings(env: _Env) -> None:
    """New coordination knobs come from config; omitted keys keep safe defaults."""
    target = env.root / "target.json"
    target.write_text('{"retrieve_top_k": 5}', encoding="utf-8")
    config = {
        "kind": "report_store_runner",
        "baseline_store": str(env.baseline), "baseline_task_id": BASELINE_RUN,
        "baseline_batch_id": BASELINE_BATCH, "baseline_system_version": BEFORE,
        "current_version": {
            "kind": "retrieval_config", "path": str(target), "target_id": TARGET,
        },
        "dependency_root": str(env.root), "adapter_config": str(env.root / "adapter.yaml"),
        "base_url": "http://127.0.0.1:19999", "qa_path": str(env.qa),
        "dataset_id": QA, "dataset_version": env.version, "target_id": TARGET,
        "adapter_id": ADAPTER, "track": "PRIVATE", "metric_ids": [METRIC],
        "retests_dir": str(env.retests_dir), "timeout_s": 5,
        "lease_s": 1.5, "wait_s": 2.0, "poll_interval_s": 0.01, "max_attempts": 2,
        "max_polls": 4, "window_s": 120,
    }
    config_path = env.root / "retest_provider.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    coordinator = build_retest_coordinator(object(), config_path)
    provider = coordinator.provider
    assert isinstance(provider, ReportStoreRetestProvider)
    assert provider.lease_seconds == 1.5
    assert provider.wait_seconds == 2.0
    assert provider.poll_interval_s == 0.01
    assert provider.max_attempts == 2
    assert coordinator.max_polls == 4
    assert coordinator.window == timedelta(seconds=120)

    for key in ("lease_s", "wait_s", "poll_interval_s", "max_attempts"):
        config.pop(key)
    defaults_path = env.root / "retest_provider_defaults.json"
    defaults_path.write_text(json.dumps(config), encoding="utf-8")
    default_provider = build_retest_coordinator(object(), defaults_path).provider
    assert default_provider.lease_seconds >= default_provider.timeout_s
    assert default_provider.wait_seconds == 30.0
    assert default_provider.max_attempts == 3


def test_run_metrics_runner_forces_auto_agent_off_in_child_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retest runner child must never auto-start the evolution agent.

    The dependency runner enables ``run_auto_agent_after_evaluation`` by
    default for T2/T3 formal batches once shared input is written.  A
    rollback retest only measures the restored target, so the child env is
    forced to ``OPENKB_EVAL_AGENT_AUTO=0`` even when the parent env says 1.
    """
    runner_env = _Env(tmp_path)
    provider = runner_env.build()
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = list(command)
        captured["env"] = dict(kwargs["env"])
        store_path = Path(command[command.index("--store") + 1])
        store_path.write_bytes(b"")  # satisfy the runner-output existence check
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setenv("OPENKB_EVAL_AGENT_AUTO", "1")  # must not leak into the child
    monkeypatch.setattr(subprocess, "run", fake_run)
    out_dir = tmp_path / "runner_env_check"
    provider._run_metrics_runner(out_dir)

    child_env = captured["env"]
    assert isinstance(child_env, dict)
    assert child_env["OPENKB_EVAL_AGENT_AUTO"] == "0"
    # Every other runner side-effect path remains redirected away from the
    # read-only dependency checkout.
    assert child_env["OPENKB_EVAL_ROOT"] == str(out_dir / "runner_root")
    assert child_env["OPENKB_EVAL_AGENT_SHARED_DB"] == str(out_dir / "agent_shared_v13.sqlite3")
    assert child_env["OPENKB_EVAL_AGENT_AUTO_STATE_DIR"] == str(out_dir / "agent_auto_runs")
    # The runner command still uses the declared real runner script.
    command = captured["command"]
    assert isinstance(command, list)
    assert str(runner_env.root / "scripts" / "metrics_run_adapter.py") in command
