"""W3: automatic rollback retest, recovery archive and restart idempotency."""
from __future__ import annotations

from contextlib import closing
from datetime import timedelta
from pathlib import Path
import json
import sqlite3
import time

import pytest

from openkb_eval.agent_core.models import (
    ChangeContent, ChangeProposal, DatasetRef, EvidenceRef, EvidenceSource,
    MetricResultStatus, ProposalStatus, ProposalType, RiskLevel,
)
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore
from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL
from openkb_eval.evolve.proposal_lifecycle import (
    ApprovalDecision, ImplementationReceipt, ProposalLifecycleError, ProposalLifecycleService,
    RollbackReceipt,
)
from openkb_eval.evolve.proposal_store import ProposalSubmission
from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider
from openkb_eval.evolve.rollback_retest import RollbackRetestCoordinator
from openkb_eval.evolve.verification_metric import (
    GainThreshold, VerificationGainPolicy, VerificationMetricBatch, VerificationMetricResult,
    VerificationRequest, VerificationScope,
)

TARGET = "s4_candidates"
ADAPTER = "httpjson"
QA = "QA-D1"
VERSION = "cb1e9b17e35e8f17"
METRIC = "recall_in_domain"
BASELINE_RUN = "RUN-20261220-0001"
BASELINE_BATCH = "88c8c30811634344944808f049644989"
BEFORE = "sha256:before"
AFTER = "sha256:after"


def _scope() -> VerificationScope:
    return VerificationScope(
        target_id=TARGET, adapter_id=ADAPTER, track="PRIVATE",
        datasets=(DatasetRef(dataset_id=QA, dataset_version=VERSION),), sampling_ref="all",
    )


def _batch(*, task_id: str = BASELINE_RUN, batch_id: str = BASELINE_BATCH,
           version: str = BEFORE, measured_at=None, value: float = 0.8492,
           request: VerificationRequest | None = None, reason: str | None = None,
           diagnostic: bool = False, run_id: str = BASELINE_RUN) -> VerificationMetricBatch:
    measured_at = measured_at or (utcnow() - timedelta(days=1))
    return VerificationMetricBatch(
        task_id=task_id, batch_id=batch_id, scope=_scope(), measured_at=measured_at,
        system_version=version, is_mock=False, retest=request.binding if request else None,
        metrics=(VerificationMetricResult(
            metric_id=METRIC, metric_version="registry-v1:policy-v1", unit="ratio",
            status=MetricResultStatus.MEASURABLE, value=value, sample_size=252,
            result_ref=f"report-store://{batch_id}/{METRIC}?run={run_id}&task={task_id}",
            dataset_id=QA, reason=reason,
        ),),
    )


class _Provider:
    def __init__(self) -> None:
        self.baseline_batch = _batch()
        self.ready = False
        self.incomparable = False
        self.submit_calls = 0
        self.lookup_calls = 0
        self.requests: list[VerificationRequest] = []

    def baseline(self, record):
        return self.baseline_batch

    def read_baseline(self, task_id: str, batch_id: str):
        assert (task_id, batch_id) == (BASELINE_RUN, BASELINE_BATCH)
        return self.baseline_batch

    def submit(self, request: VerificationRequest) -> str:
        self.submit_calls += 1
        self.requests.append(request)
        return "RETEST-1234567890abcdef1234"

    def lookup(self, request: VerificationRequest):
        self.lookup_calls += 1
        if not self.ready:
            return None
        batch = _batch(
            task_id=request.task_id, batch_id="new-real-batch-001", version=request.system_version,
            measured_at=utcnow() + timedelta(microseconds=self.lookup_calls),
            value=0.8492, request=request,
        )
        if self.incomparable:
            metric = batch.metrics[0].model_copy(update={
                "status": MetricResultStatus.UNCERTAIN,
                "reason": "qualification.reportable=false",
            })
            batch = batch.model_copy(update={"metrics": (metric,)})
        return batch


def _formal(tmp_path: Path) -> tuple[sqlite3.Connection, FormalProposalStore, str]:
    conn = sqlite3.connect(tmp_path / "formal.sqlite")
    conn.executescript(DEFAULT_DDL.read_text(encoding="utf-8"))
    with conn:
        conn.execute(
            "INSERT INTO event (event_code, metric_code, metric_value, target_value, "
            "breach_value, breach_desc, level, created_at) VALUES "
            "('EVENT', 'recall_in_domain', 0.8492, 0.9, 0.0508, 'real batch below target', 'T2', '2026-12-20')",
        )
        conn.execute(
            "INSERT INTO evolution_loop (loop_code, event_id, level, trigger_desc, started_at) "
            "VALUES ('LOOP', 1, 'T2', 'real batch below target', '2026-12-20')",
        )
        conn.execute(
            "INSERT INTO attribution_record (attribution_code,event_id,loop_id,status,"
            "root_cause_class,hypothesis,created_at) VALUES "
            "('ATTR',1,1,'SUFFICIENT_EVIDENCE','RETRIEVAL','real retrieval result','2026-12-20')",
        )
        conn.execute(
            "INSERT INTO evidence (evidence_code,evidence_type,title,detail,created_at) "
            "VALUES ('W3-r1-EV-01','metric','real report-store batch','real batch','2026-12-20')",
        )
    return conn, FormalProposalStore(conn, payload_root=tmp_path / "payloads"), "proposal:W3"


def _seed_applied(conn: sqlite3.Connection, store: FormalProposalStore,
                  tmp_path: Path) -> tuple[str, ProposalLifecycleService]:
    submission = ProposalSubmission(
        run_id="W3", round=1, target_id=TARGET, recipe_id="RCP-W3", is_mock=False,
        proposal=ChangeProposal(
            proposal_id="PROP-W3", incident_ref="EVENT", attribution_ref="ATTR",
            proposal_type=ProposalType.RETRIEVAL_CONFIG, target_component="s4_candidates.retrieval",
            change_content=ChangeContent(before={"target_value": 0.9}, after={"target_value": 0.92}),
            rationale="W3 controlled reversible target-line change", evidence_chain=["EV-01"],
            expected_gain="rollback should restore the original target version",
            rollback_plan="restore original target line", risk_level=RiskLevel.HIGH,
        ),
        evidence=(EvidenceRef(
            evidence_id="EV-01", source=EvidenceSource.METRIC_RESULT,
            locator=f"report-store://{BASELINE_BATCH}/{METRIC}?run={BASELINE_RUN}",
            supports="below target", produced_by_step=1, is_mock=False,
        ),),
    )
    store.save_drafts(1, 1, [submission], evidence_codes={"EV-01": "W3-r1-EV-01"})
    queued = store.enqueue([submission])[0].record
    assert queued is not None
    ref = queued.proposal_ref
    common = dict(
        approval_role=lambda actor, _sub: {"qa": "quality", "ops": "operations"}.get(actor),
        authorize_executor=lambda actor, _sub: actor == "executor",
        authorize_rollback=lambda *_: True,
        authorize_rollback_request=lambda *_: True,
    )
    def receipt_for(request):
        applied_at = utcnow()
        return ImplementationReceipt(
            proposal_ref=request.proposal_ref, request_id=request.request_id,
            executor_id=request.executor_id, target_id=request.target_id,
            target_component=request.target_component, is_mock=request.is_mock,
            receipt_ref="IMPL-W3", status="APPLIED", before_version=BEFORE,
            after_version=AFTER, effective_at=applied_at,
        )

    lifecycle = ProposalLifecycleService(store, lookup_receipt=receipt_for, **common)
    lifecycle.record_approval(ref, actor_id="qa", decision=ApprovalDecision.APPROVE)
    lifecycle.record_approval(ref, actor_id="ops", decision=ApprovalDecision.APPROVE)
    lifecycle.register_implementation_request(ref, actor_id="executor", request_id="impl-w3")
    applied = lifecycle.refresh_implementation(ref, actor_id="executor", request_id="impl-w3")
    assert applied.record.status is ProposalStatus.APPLIED
    conn.commit()
    return ref, lifecycle


def _seed_applied_rollback(conn: sqlite3.Connection, store: FormalProposalStore,
                           tmp_path: Path) -> tuple[str, str]:
    ref, lifecycle = _seed_applied(conn, store, tmp_path)
    registered = lifecycle.register_rollback_request(
        ref, actor_id="executor", request_id="revoke-w3",
        authorization_ref="change-request:" + ref, reason="W3 rollback retest",
    )
    req = registered.event.detail["request"]
    rolled = lifecycle.record_rollback(ref, actor_id="executor", receipt=RollbackReceipt(
        implementation_event_ref=req["implementation_event_ref"], authorization_ref=req["authorization_ref"],
        receipt_ref="ROLLBACK-W3", executor_id="executor", target_id=TARGET,
        target_component=req["target_component"], is_mock=False, status="SUCCEEDED",
        before_version=AFTER, after_version=BEFORE, executed_at=utcnow(), request_id="revoke-w3",
    ))
    conn.commit()
    return ref, rolled.event.event_ref


def test_rollback_retest_archives_once_and_survives_replay(tmp_path: Path) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _rollback_ref = _seed_applied_rollback(conn, store, tmp_path)
        provider = _Provider()
        coordinator = RollbackRetestCoordinator(store, provider)
        pending = coordinator.after_revoke(ref, reason="撤销后自动复测")
        assert pending["status"] == "RETEST_PENDING"
        assert provider.submit_calls == 1
        assert store.get_rollback_recovery(ref) is None

        # A fresh coordinator (process restart) resumes the same request and task.
        provider.ready = True
        restarted = RollbackRetestCoordinator(store, provider)
        archived = restarted.after_revoke(ref, reason="重启后继续自动复测")
        assert archived["status"] == "ROLLED_BACK_ARCHIVED"
        assert provider.submit_calls == 1
        archive = store.get_rollback_recovery(ref)
        assert archive and archive["verdict"] == "recovery_verified"
        assert archive["kind"] == "rollback_recovery_not_gain"
        assert archive["task_id"] == "RETEST-1234567890abcdef1234"
        assert archive["source_run_id"] == "RUN-20261220-0001"
        assert conn.execute("SELECT count(*) FROM rollback_recovery_archive").fetchone()[0] == 1
        assert store.get_archive(ref) is None  # never a gain verdict
        record = store.get(ref)
        assert record and record.status is ProposalStatus.APPLIED

        replay = RollbackRetestCoordinator(store, provider).after_revoke(ref, reason="重复")
        assert replay["status"] == "ROLLED_BACK_ARCHIVED"
        assert provider.submit_calls == 1
        assert conn.execute("SELECT count(*) FROM rollback_recovery_archive").fetchone()[0] == 1
    finally:
        conn.close()


def test_issue_observation_is_not_archived(tmp_path: Path) -> None:
    conn, store, _ = _formal(tmp_path)

    class BadProvider(_Provider):
            def lookup(self, request):
                # A same-version batch with a missing selected metric is non-comparable.
                return _batch(
                    task_id=request.task_id, batch_id="bad-batch-001",
                    version="sha256:wrong-restored-version",
                    measured_at=request.requested_at + timedelta(milliseconds=1),
                    request=request,
                )

    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        provider = BadProvider()
        result = RollbackRetestCoordinator(store, provider).after_revoke(ref, reason="验证不可比观察")
        assert result["status"] == "RETEST_BLOCKED"
        assert result["event"]["issues"]
        assert result["issues"]
        assert "SYSTEM_VERSION_MISMATCH" in result["issues"]
        assert store.get_rollback_recovery(ref) is None
    finally:
        conn.close()


def test_recover_pending_skips_archived_and_resumes_pending(tmp_path: Path) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        provider = _Provider()
        coordinator = RollbackRetestCoordinator(store, provider)
        assert coordinator.after_revoke(ref)["status"] == "RETEST_PENDING"
        provider.ready = True
        results = RollbackRetestCoordinator(store, provider).recover_pending()
        assert len(results) == 1 and results[0]["status"] == "ROLLED_BACK_ARCHIVED"
        assert RollbackRetestCoordinator(store, provider).recover_pending() == []
        assert provider.submit_calls == 1
    finally:
        conn.close()


def test_restart_after_submit_error_archives_observation_whose_task_was_unknown(tmp_path: Path) -> None:
    conn, store, _ = _formal(tmp_path)
    from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError

    class FirstFailureProvider(_Provider):
        def __init__(self) -> None:
            super().__init__()
            self.fail = True

        def submit(self, request):
            self.submit_calls += 1
            if self.fail:
                raise ProposalLifecycleError("METRIC_SUBMISSION_REJECTED", "probe was unavailable")
            return "RETEST-first-failure-task1"

        def lookup(self, request):
            self.lookup_calls += 1
            return _batch(
                task_id="RETEST-first-failure-task1", batch_id="new-after-restart-001",
                version=request.system_version, measured_at=request.requested_at,
                request=request,
            )

    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        provider = FirstFailureProvider()
        with pytest.raises(ProposalLifecycleError, match="probe was unavailable"):
            RollbackRetestCoordinator(store, provider).after_revoke(ref, reason="first attempt")
        assert provider.submit_calls == 1
        # The registered retry cannot know the task id yet, but the recovered
        # provider observation supplies it.  A single restart must archive it.
        provider.fail = False
        result = RollbackRetestCoordinator(store, provider).after_revoke(ref, reason="restart")
        assert result["status"] == "ROLLED_BACK_ARCHIVED", result
        assert result["task_id"] == "RETEST-first-failure-task1"
        assert store.get_rollback_recovery(ref)["task_id"] == "RETEST-first-failure-task1"
    finally:
        conn.close()


def _write_report_store(path: Path, *, run_id: str, batch_id: str, value: float,
                        finished_at: str, status: str = "completed",
                        record_kind: str = "formal", reportable: bool = True,
                        diagnostic_id=None) -> None:
    result = {
        "metric_id": METRIC, "metric_run_id": f"{METRIC}:{QA}", "task_id": TARGET,
        "adapter_id": ADAPTER, "tested_system": TARGET, "track": "PRIVATE",
        "value": value, "unit": "ratio", "status": "red" if value < 0.9 else "observation",
        "reason": None, "diagnostic_id": diagnostic_id, "record_kind": record_kind,
        "confidence_interval": {"lower": value - 0.01, "upper": value + 0.01},
        "sample": {"valid_count": 252, "total_count": 252},
        "coverage": {"complete": True, "selected_count": 252},
        "qualification": {"reportable": reportable, "reason": None},
        "datasets": [{"dataset_id": QA, "version": VERSION, "sampling_strategy": "all",
                      "selected_count": 252}],
        "provenance": {"registry_version": "registry-v1", "scoring_version": "policy-v1",
                       "trigger_level": "T2", "material_origin": None,
                       "system_version": BEFORE},
    }
    payload = {"batch_id": batch_id, "scope": {
        "task_id": TARGET, "adapter_id": ADAPTER, "tested_system": TARGET, "track": "PRIVATE",
    }, "status": status, "finished_at": finished_at, "results": [result]}
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL)")
        conn.execute("CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
        import json
        conn.execute("INSERT INTO eval_batches VALUES (?,?,?)", (batch_id, TARGET, json.dumps(payload)))
        conn.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (batch_id, run_id))
        conn.commit()


def _request(provider: ReportStoreRetestProvider) -> VerificationRequest:
    binding = __import__("openkb_eval.evolve.verification_metric", fromlist=["RetestBinding"]).RetestBinding(
        proposal_ref="proposal:W3", cycle_id="rollback:one", request_id="retest:w3-one",
    )
    now = utcnow()
    return VerificationRequest(
        binding=binding,
        cycle=__import__("openkb_eval.evolve.verification_metric", fromlist=["VerificationCycle"]).VerificationCycle(
            cycle_id="rollback:one", starts_at=now - timedelta(seconds=1), ends_at=now + timedelta(hours=1),
        ),
        requested_at=now, scope=provider.scope, system_version=BEFORE,
        source_task_id=BASELINE_RUN, source_batch_id=BASELINE_BATCH,
        metric_versions={METRIC: "registry-v1:policy-v1"}, is_mock=False,
    )


def _provider(tmp_path: Path, current: list[str]) -> ReportStoreRetestProvider:
    global VERSION
    qa = tmp_path / "qa.jsonl"
    qa.write_text('{"case_id":"c1"}\n', encoding="utf-8")
    version = __import__("hashlib").sha256(qa.read_bytes()).hexdigest()[:16]
    VERSION = version
    baseline = tmp_path / "baseline.db"
    _write_report_store(
        baseline, run_id=BASELINE_RUN, batch_id=BASELINE_BATCH, value=0.8492,
        finished_at="2026-12-20T11:07:15+00:00",
    )
    return ReportStoreRetestProvider(
        baseline_store=baseline, baseline_task_id=BASELINE_RUN,
        baseline_batch_id=BASELINE_BATCH, baseline_system_version=BEFORE,
        current_version=lambda: current[0], dependency_root=tmp_path,
        adapter_config=tmp_path / "adapter.yaml", base_url="http://127.0.0.1:18999",
        qa_path=qa, dataset_id=QA, dataset_version=version, target_id=TARGET,
        adapter_id=ADAPTER, track="PRIVATE", metric_ids=[METRIC],
        retests_dir=tmp_path / "retests", prefix=TARGET,
    )


def test_report_store_provider_recovers_real_runner_output_after_timeout(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "adapter.yaml").write_text("name: fixture\n", encoding="utf-8")
    script = tmp_path / "scripts" / "metrics_run_adapter.py"
    script.write_text("# fixture runner placeholder\n", encoding="utf-8")
    current = [BEFORE]
    # _provider creates the script itself in dependency_root; put QA/store pieces in tmp_path.
    provider = _provider(tmp_path, current)
    req = _request(provider)
    invocations = []

    def fake_runner(out_dir: Path):
        invocations.append(out_dir)
        if len(invocations) == 1:
            out_dir.mkdir(parents=True, exist_ok=True)
            _write_report_store(
                out_dir / "report_store.db", run_id="RUN-20261221-0001",
                batch_id="new-batch-000000000000000000000001", value=0.8492,
                finished_at=utcnow().isoformat(),
            )
            # Process died after the real runner wrote its completed batch but
            # before the provider ledger recorded completion.
            raise TimeoutError("simulated parent timeout")

    provider._run_metrics_runner = fake_runner  # type: ignore[method-assign]
    with pytest.raises(TimeoutError):
        provider.submit(req)
    with closing(provider._connect()) as status_db:
        assert status_db.execute(
            "SELECT status FROM retest_requests WHERE request_id=?", (req.binding.request_id,),
        ).fetchone()[0] == "unknown"
    batch = provider.lookup(req)
    assert batch is not None and batch.retest == req.binding
    assert batch.task_id == provider._task_id(req.binding.request_id) and batch.task_id != req.source_task_id
    assert batch.batch_id == "new-batch-000000000000000000000001" and batch.batch_id != req.source_batch_id
    assert "RUN-20261221-0001" in batch.metrics[0].result_ref
    assert batch.metrics[0].value == pytest.approx(0.8492)
    assert len(invocations) == 1
    assert provider.submit(req) == batch.task_id
    assert provider.lookup(req) == batch
    assert len(invocations) == 1


def test_report_store_provider_rejects_version_drift_without_running(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "adapter.yaml").write_text("name: fixture\n", encoding="utf-8")
    (tmp_path / "scripts" / "metrics_run_adapter.py").write_text("# fixture\n", encoding="utf-8")
    current = [BEFORE]
    provider = _provider(tmp_path, current)
    req = _request(provider)
    current[0] = AFTER
    invocations = []
    provider._run_metrics_runner = lambda out_dir: invocations.append(out_dir)  # type: ignore[method-assign]
    from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
    with pytest.raises(ProposalLifecycleError, match="当前目标版本"):
        provider.submit(req)
    assert invocations == []


def test_report_store_provider_maps_baseline_without_mocking(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "adapter.yaml").write_text("name: fixture\n", encoding="utf-8")
    (tmp_path / "scripts" / "metrics_run_adapter.py").write_text("# fixture\n", encoding="utf-8")
    current = [BEFORE]
    provider = _provider(tmp_path, current)
    batch = provider.baseline(None)
    assert batch.task_id == BASELINE_RUN and batch.batch_id == BASELINE_BATCH
    assert batch.system_version == BEFORE and batch.is_mock is False
    assert batch.metrics[0].value == pytest.approx(0.8492)
    assert batch.metrics[0].status is MetricResultStatus.MEASURABLE
    assert batch.retest is None
    assert provider.baseline({"unused": True}) == batch


def test_formal_revoke_retest_replay_and_manual_retry_share_one_archive(tmp_path: Path) -> None:
    from openkb_eval.agent_core.agent_settings import Approver
    from openkb_eval.evolve.approval_guard import ApprovalRoster
    from openkb_eval.evolve.management.common import RequestMeta
    from formal_server import FormalManagementService

    conn, store, _ = _formal(tmp_path)
    ref, _lifecycle = _seed_applied(conn, store, tmp_path)

    class Router:
        rollback_calls = 0

        def lookup_implementation(self, request):
            return None

        def current_version(self, request):
            return BEFORE

        def lookup_rollback(self, request):
            return None

        def execute_rollback(self, request):
            self.rollback_calls += 1
            return RollbackReceipt(
                implementation_event_ref=request.implementation_event_ref,
                authorization_ref=request.authorization_ref, receipt_ref="ROLL-FORMAL-W3",
                executor_id=request.executor_id, target_id=request.target_id,
                target_component=request.target_component, is_mock=request.is_mock,
                status="SUCCEEDED", before_version=request.before_version,
                after_version=request.restore_version, executed_at=utcnow(),
                request_id=request.request_id,
            )

    router = Router()
    roster = ApprovalRoster(approvers=(Approver("qa", "quality"), Approver("ops", "operations")))
    service = FormalManagementService(
        tmp_path / "formal.sqlite", roster=roster, router=router,
        evidence_dir=tmp_path / "payloads",
    )
    try:
        provider = _Provider()
        provider.ready = True
        service._retest_coordinator = RollbackRetestCoordinator(service._formal_store, provider)
        meta = RequestMeta(user="ops", role="operator")
        first = service.revoke_change_request(ref, {"reason": "W3 formal revoke"}, meta).body["data"]
        assert first["status"] == "SUCCEEDED" and first["replayed"] is False
        assert first["retest_state"] == "ARCHIVED"
        assert first["retest"]["status"] == "ROLLED_BACK_ARCHIVED"
        assert router.rollback_calls == 1 and provider.submit_calls == 1

        replay = service.revoke_change_request(ref, {"reason": "W3 formal revoke"}, meta).body["data"]
        assert replay["replayed"] is True and replay["retest_state"] == "ARCHIVED"
        assert router.rollback_calls == 1 and provider.submit_calls == 1

        manual = service.retest_change_request(ref, {"reason": "resume retest"}, meta).body["data"]
        assert manual["status"] == "ROLLED_BACK_ARCHIVED"
        assert provider.submit_calls == 1

        detail = service.get_change_request(ref, meta).body["data"]
        recovery = detail["rollback_recovery"]
        assert recovery["verdict"] == "recovery_verified"
        assert recovery["task_id"] == "RETEST-1234567890abcdef1234"
        assert service._formal_store.get_archive(ref) is None
    finally:
        service.close()
        conn.close()


def test_incomparable_terminal_retest_blocks_and_never_reports_dispatched(
    tmp_path: Path,
) -> None:
    """A terminal UNCERTAIN observation must not look like slow progress forever."""
    from openkb_eval.agent_core.agent_settings import Approver
    from openkb_eval.evolve.approval_guard import ApprovalRoster
    from openkb_eval.evolve.management.common import ApiError, RequestMeta
    from formal_server import FormalManagementService

    conn, store, _ = _formal(tmp_path)
    ref, _lifecycle = _seed_applied(conn, store, tmp_path)

    class Router:
        def lookup_implementation(self, request):
            return None

        def lookup_rollback(self, request):
            return None

        def execute_rollback(self, request):
            return RollbackReceipt(
                implementation_event_ref=request.implementation_event_ref,
                authorization_ref=request.authorization_ref, receipt_ref="ROLL-INCOMPARABLE",
                executor_id=request.executor_id, target_id=request.target_id,
                target_component=request.target_component, is_mock=request.is_mock,
                status="SUCCEEDED", before_version=request.before_version,
                after_version=request.restore_version, executed_at=utcnow(),
                request_id=request.request_id,
            )

    roster = ApprovalRoster(approvers=(Approver("qa", "quality"), Approver("ops", "operations")))
    service = FormalManagementService(
        tmp_path / "formal.sqlite", roster=roster, router=Router(),
        evidence_dir=tmp_path / "payloads",
    )
    try:
        provider = _Provider()
        provider.ready = True
        provider.incomparable = True
        service._retest_coordinator = RollbackRetestCoordinator(
            service._formal_store, provider, max_polls=5,
        )
        meta = RequestMeta(user="ops", role="operator")
        revoked = service.revoke_change_request(
            ref, {"reason": "baseline is not reportable"}, meta,
        ).body["data"]
        assert revoked["status"] == "SUCCEEDED"
        assert revoked["retest_state"] == "BLOCKED"
        assert revoked["retest_error_code"] == "RETEST_OBSERVATION_NOT_COMPARABLE"
        assert revoked["retest_retryable"] is False
        assert revoked["retest"]["status"] == "RETEST_BLOCKED"
        assert "UNCERTAIN" in (revoked["retest_error"] or "")
        # A terminal observation returns immediately, not after max_polls.
        assert provider.lookup_calls == 1 and provider.submit_calls == 1
        assert service._formal_store.get_rollback_recovery(ref) is None
        assert service._formal_store.get_archive(ref) is None

        detail = service.get_change_request(ref, meta).body["data"]
        assert detail["rollback_recovery"] is None
        blocked = [
            item for item in detail["recovery_issues"]
            if item["event_type"] == "RETEST_BLOCKED"
        ]
        assert len(blocked) == 1
        assert blocked[0]["state"] == "ROLLBACK_SUCCEEDED_RETEST_BLOCKED"
        assert "UNCERTAIN" in blocked[0]["reason"]

        with pytest.raises(ApiError) as caught:
            service.retest_change_request(ref, {"reason": "try again"}, meta)
        assert caught.value.http_status == 409
        assert caught.value.data["retest_error_code"] == "RETEST_OBSERVATION_NOT_COMPARABLE"
        assert caught.value.data["retest_retryable"] is False
        # An already-terminal blocked observation is replayed from durable
        # state without calling the provider or creating another request.
        assert provider.lookup_calls == 1 and provider.submit_calls == 1
        assert service._formal_store.get_rollback_recovery(ref) is None
    finally:
        service.close()
        conn.close()


# ------------------------------------------------- HTTP provider fault injection

_HTTP_SCOPE_VERSION = "qa-fixture-v1"


def _verification_events(store: FormalProposalStore, ref: str) -> list:
    record = store.get(ref)
    assert record is not None
    return [event for event in record.later_events if event.event_type == "VERIFICATION"]


def _phase(events: list, name: str) -> list:
    return [event for event in events if (event.detail or {}).get("phase") == name]


class _HttpRetestTransport:
    """In-memory ``VerificationTransport`` with deterministic fault injection.

    This is a local test double around the real ``HttpVerificationMetric``
    mapping code.  It proves request/idempotency-key/reportable/version
    handling; it is not evidence of a live metric service.
    """

    def __init__(
        self, *, baseline_version: str = BEFORE, dataset_version: str = _HTTP_SCOPE_VERSION,
    ) -> None:
        self.timeout_s = 5.0
        self.baseline_version = baseline_version
        self.dataset_version = dataset_version
        self.baseline_finished_at = (utcnow() - timedelta(days=1)).isoformat()
        self.retest_finished_at: str | None = None
        self.retest_task_id = "task_retest_http_fixture_01"
        self.retest_batch_id = "batch_http_retest_fixture_01"
        self.create_calls: list[tuple[str, dict]] = []
        self.detail_calls: list[str] = []
        self.result_calls: list[dict] = []
        self.create_failures = 0
        self.create_always_timeout = False
        self.detail_failures = 0
        self.result_failures = 0
        self.retest_running_polls = 0
        self.retest_task_status = "completed"
        self.reportable = True
        self.diagnostic_id: str | None = None
        self.record_kind = "formal"
        self.material_origin = "registered_resources"
        self.retest_value = 0.0952

    # -- VerificationTransport surface -----------------------------------

    def create(self, body: dict, key: str) -> str:
        self.create_calls.append((key, json.loads(json.dumps(body))))
        if self.create_always_timeout or len(self.create_calls) <= self.create_failures:
            raise TimeoutError("fixture: create response lost")
        if self.retest_finished_at is None:
            self.retest_finished_at = utcnow().isoformat()
        return self.retest_task_id

    def detail(self, task_id: str) -> dict:
        self.detail_calls.append(task_id)
        if task_id == self.retest_task_id:
            if self.detail_failures > 0:
                self.detail_failures -= 1
                raise TimeoutError("fixture: task detail timed out")
            if self.retest_running_polls > 0:
                self.retest_running_polls -= 1
                return self._task_reply(task_id, None, status="running")
            assert self.retest_finished_at is not None
            return self._task_reply(
                task_id, self.retest_finished_at, status=self.retest_task_status,
            )
        if task_id == BASELINE_RUN:
            return self._task_reply(task_id, self.baseline_finished_at)
        raise AssertionError(f"unexpected metric task: {task_id}")

    def result(self, code: str, query: dict) -> dict:
        assert code == METRIC
        self.result_calls.append(dict(query))
        task_id = query["task_id"]
        if task_id == self.retest_task_id and self.result_failures > 0:
            self.result_failures -= 1
            raise TimeoutError("fixture: metric result timed out")
        if task_id == BASELINE_RUN:
            return self._row(task_id, BASELINE_BATCH, 0.8492)
        if task_id == self.retest_task_id:
            return self._row(task_id, self.retest_batch_id, self.retest_value)
        raise AssertionError(f"unexpected metric task: {task_id}")

    # -- fixture payloads -------------------------------------------------

    @staticmethod
    def _task_reply(task_id: str, finished_at: str | None, *, status: str = "completed") -> dict:
        return {
            "task": {
                "id": task_id, "adapter_id": ADAPTER, "tested_system": TARGET,
                "dataset_ids": [QA], "trigger_level": "T2", "status": status,
                "finished_at": finished_at,
            },
            "metrics": [{
                "metric_id": METRIC, "metric_run_id": f"{METRIC}:{QA}",
                "dataset_ids": [QA],
            }],
        }

    def _row(self, task_id: str, batch_id: str, value: float) -> dict:
        is_retest = task_id == self.retest_task_id
        return {
            "metric_id": METRIC, "metric_run_id": f"{METRIC}:{QA}", "task_id": task_id,
            "batch_id": batch_id, "diagnostic_id": self.diagnostic_id if is_retest else None,
            "adapter_id": ADAPTER, "tested_system": TARGET, "track": "PRIVATE",
            "status": "observation", "reason": None, "value": value, "unit": "ratio",
            "sample": {"valid_count": 21, "total_count": 21},
            "confidence_interval": {"lower": 0.0, "upper": 0.3},
            "coverage": {"complete": True, "selected_count": 21},
            # The locked baseline is always formal/reportable; the configured
            # qualification defect applies only to the retest batch.
            "qualification": {"reportable": self.reportable if is_retest else True, "reason": None},
            "record_kind": self.record_kind if is_retest else "formal",
            "provenance": {
                "trigger_level": "T2", "registry_version": "registry-v1",
                "scoring_version": "policy-v1",
                "material_origin": self.material_origin if is_retest else "registered_resources",
                "system_version": self.baseline_version,
            },
            "datasets": [{
                "dataset_id": QA, "version": self.dataset_version,
                "sampling_strategy": "all", "selected_count": 21,
            }],
        }

    def retest_calls(self) -> tuple[int, int, int]:
        return (
            len(self.create_calls),
            sum(1 for task_id in self.detail_calls if task_id == self.retest_task_id),
            sum(1 for query in self.result_calls if query.get("task_id") == self.retest_task_id),
        )


def _http_coordinator(
    store: FormalProposalStore, transport: _HttpRetestTransport,
    current_version: list[str], *, baseline_version: str = BEFORE, max_polls: int = 3,
) -> RollbackRetestCoordinator:
    from openkb_eval.agent_core.models import TriggerLevel
    from openkb_eval.evolve.rollback_retest import HttpRollbackRetestProvider
    from openkb_eval.evolve.tools.verification_http import HttpVerificationMetric

    scope = VerificationScope(
        target_id=TARGET, adapter_id=ADAPTER, track="PRIVATE",
        datasets=(DatasetRef(dataset_id=QA, dataset_version=_HTTP_SCOPE_VERSION),),
        sampling_ref="all",
    )
    metric = HttpVerificationMetric(
        transport, scope=scope, metric_ids=[METRIC], level=TriggerLevel.T2,
        baseline_version=lambda _task, _batch: baseline_version,
        current_version=lambda: current_version[0], offline_replay=False,
    )
    provider = HttpRollbackRetestProvider(
        metric, baseline_task_id=BASELINE_RUN, baseline_batch_id=BASELINE_BATCH,
    )
    return RollbackRetestCoordinator(store, provider, max_polls=max_polls)


def test_http_submit_timeout_recovers_same_request_by_idempotent_lookup(
    tmp_path: Path,
) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        transport = _HttpRetestTransport()
        transport.create_failures = 1  # first create response is lost
        current = [BEFORE]
        outcome = _http_coordinator(store, transport, current).after_revoke(
            ref, reason="撤销后自动复测",
        )
        assert outcome["status"] == "ROLLED_BACK_ARCHIVED", outcome

        # The lost create is retried only with the same Idempotency-Key and
        # the exact same body; the recovered task/batch is archived once.
        assert len(transport.create_calls) == 2
        keys = {key for key, _ in transport.create_calls}
        bodies = {json.dumps(body, sort_keys=True) for _, body in transport.create_calls}
        assert len(keys) == 1 and len(bodies) == 1
        key = next(iter(keys))
        assert key.startswith("retest:")

        events = _verification_events(store, ref)
        requests = _phase(events, "REQUEST")
        tasks = _phase(events, "TASK")
        observations = _phase(events, "OBSERVATION")
        assert len(requests) == 1 and requests[0].detail["request_id"] == key
        assert any(
            event.detail["batch"] is None
            and event.detail["issues"] == ["SUBMISSION_UNKNOWN"]
            for event in observations
        )
        # The lookup-recovered task id is durably backfilled between REQUEST
        # and the archived OBSERVATION.
        assert len(tasks) == 1
        assert tasks[0].detail["task_id"] == transport.retest_task_id
        assert tasks[0].detail["request_id"] == key
        order = {event.event_ref: index for index, event in enumerate(events)}
        batch_observation = next(
            event for event in observations if event.detail["batch"] is not None
        )
        assert order[requests[0].event_ref] < order[tasks[0].event_ref]
        assert order[tasks[0].event_ref] < order[batch_observation.event_ref]
        archive = store.get_rollback_recovery(ref)
        assert archive is not None
        assert archive["task_id"] == transport.retest_task_id
        assert archive["batch"]["batch_id"] == transport.retest_batch_id
        assert archive["batch"]["task_id"] == transport.retest_task_id
        assert store.get_archive(ref) is None

        calls_before = transport.retest_calls()
        replay = _http_coordinator(store, transport, current).after_revoke(ref, reason="重复")
        assert replay["status"] == "ROLLED_BACK_ARCHIVED" and replay["replayed"] is True
        assert transport.retest_calls() == calls_before
    finally:
        conn.close()


def test_http_submit_timeout_with_down_service_is_bounded_and_restart_recovers(
    tmp_path: Path,
) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        transport = _HttpRetestTransport()
        transport.create_always_timeout = True
        current = [BEFORE]
        outcome = _http_coordinator(store, transport, current, max_polls=3).after_revoke(
            ref, reason="指标服务不可达",
        )
        assert outcome["status"] == "RETEST_PENDING"
        assert outcome["task_id"] is None
        # One submit + one re-create per bounded poll: the retry budget is
        # max_polls (3), never an unbounded loop.
        assert len(transport.create_calls) == 4
        assert transport.retest_calls()[1] == 0  # never reached detail

        events = _verification_events(store, ref)
        requests = _phase(events, "REQUEST")
        tasks = _phase(events, "TASK")
        observations = _phase(events, "OBSERVATION")
        assert len(requests) == 1 and len(tasks) == 0
        assert [event.detail["issues"] for event in observations] == [
            ["SUBMISSION_UNKNOWN"], ["RESULT_QUERY_UNKNOWN"],
        ]
        key = requests[0].detail["request_id"]
        assert all(call_key == key for call_key, _ in transport.create_calls)
        assert len({json.dumps(body, sort_keys=True) for _, body in transport.create_calls}) == 1
        assert store.get_rollback_recovery(ref) is None
        assert store.get_archive(ref) is None

        # A fresh coordinator (process restart) with a restored service reuses
        # the durable REQUEST id; it never mints a new request or task.
        transport.create_always_timeout = False
        restarted = _http_coordinator(store, transport, current, max_polls=3)
        archived = restarted.after_revoke(ref, reason="服务恢复后手工重试")
        assert archived["status"] == "ROLLED_BACK_ARCHIVED", archived
        assert len(transport.create_calls) == 5
        assert all(call_key == key for call_key, _ in transport.create_calls)
        assert len({json.dumps(body, sort_keys=True) for _, body in transport.create_calls}) == 1
        archive = store.get_rollback_recovery(ref)
        assert archive is not None
        assert archive["task_id"] == transport.retest_task_id
        assert archive["batch"]["batch_id"] == transport.retest_batch_id
        assert len(_phase(_verification_events(store, ref), "REQUEST")) == 1
        recovered_tasks = _phase(_verification_events(store, ref), "TASK")
        assert len(recovered_tasks) == 1
        assert recovered_tasks[0].detail["task_id"] == transport.retest_task_id
        assert recovered_tasks[0].detail["request_id"] == key

        # Once archived, replay and manual retry are pure reads: no provider
        # call, no new event, no new archive.
        events_before = len(_verification_events(store, ref))
        calls_before = transport.retest_calls()
        manual = restarted.after_revoke(ref, reason="再次手工重试")
        assert manual["status"] == "ROLLED_BACK_ARCHIVED" and manual["replayed"] is True
        assert transport.retest_calls() == calls_before
        assert len(_verification_events(store, ref)) == events_before
        assert conn.execute("SELECT count(*) FROM rollback_recovery_archive").fetchone()[0] == 1
    finally:
        conn.close()


def test_http_task_known_lookup_timeout_restart_archives_without_resubmit(
    tmp_path: Path,
) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        transport = _HttpRetestTransport()
        transport.detail_failures = 5  # task detail is down after create succeeds
        current = [BEFORE]
        outcome = _http_coordinator(store, transport, current, max_polls=2).after_revoke(
            ref, reason="受理成功后回查超时",
        )
        assert outcome["status"] == "RETEST_PENDING"
        assert outcome["task_id"] == transport.retest_task_id
        assert len(transport.create_calls) == 1  # create accepted once, never reshaped

        events = _verification_events(store, ref)
        tasks = _phase(events, "TASK")
        observations = _phase(events, "OBSERVATION")
        assert len(tasks) == 1 and tasks[0].detail["task_id"] == transport.retest_task_id
        assert tasks[0].detail["request_id"] == transport.create_calls[0][0]
        assert [event.detail["issues"] for event in observations] == [["RESULT_QUERY_UNKNOWN"]]
        assert store.get_rollback_recovery(ref) is None

        transport.detail_failures = 0
        restarted = _http_coordinator(store, transport, current, max_polls=3)
        archived = restarted.after_revoke(ref, reason="服务恢复后继续回查")
        assert archived["status"] == "ROLLED_BACK_ARCHIVED", archived
        assert len(transport.create_calls) == 1  # known task: lookup never re-creates
        assert len(_phase(_verification_events(store, ref), "TASK")) == 1
        archive = store.get_rollback_recovery(ref)
        assert archive is not None
        assert archive["task_id"] == transport.retest_task_id
        assert archive["batch"]["batch_id"] == transport.retest_batch_id
        assert archive["batch"]["retest"]["request_id"] == transport.create_calls[0][0]
        assert store.get_archive(ref) is None

        calls_before = transport.retest_calls()
        replay = restarted.after_revoke(ref, reason="重复")
        assert replay["status"] == "ROLLED_BACK_ARCHIVED" and replay["replayed"] is True
        assert transport.retest_calls() == calls_before
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("reportable", "diagnostic_id", "record_kind", "material_origin"),
    [
        (False, None, "formal", "registered_resources"),
        (True, "diag-other-request", "formal", "registered_resources"),
        (True, None, "diagnostic", "registered_resources"),
        (True, None, "formal", "synthetic_fixture"),
    ],
    ids=["not-reportable", "diagnostic-linked", "non-formal-kind", "synthetic-origin"],
)
def test_http_non_comparable_terminal_blocks_and_never_resubmits(
    tmp_path: Path, reportable: bool, diagnostic_id: str | None,
    record_kind: str, material_origin: str,
) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        transport = _HttpRetestTransport()
        transport.reportable = reportable
        transport.diagnostic_id = diagnostic_id
        transport.record_kind = record_kind
        transport.material_origin = material_origin
        current = [BEFORE]
        outcome = _http_coordinator(store, transport, current, max_polls=5).after_revoke(
            ref, reason="验证正式可报资格边界",
        )
        assert outcome["status"] == "RETEST_BLOCKED", outcome
        assert outcome["issues"] == [f"{METRIC}:UNCERTAIN"]
        assert outcome["task_id"] == transport.retest_task_id
        assert len(transport.create_calls) == 1
        assert transport.retest_calls() == (1, 1, 1)
        assert store.get_rollback_recovery(ref) is None
        assert store.get_archive(ref) is None
        events = _verification_events(store, ref)
        blocked = _phase(events, "OBSERVATION")
        assert len(blocked) == 1 and blocked[0].detail["issues"] == [f"{METRIC}:UNCERTAIN"]
        assert blocked[0].detail["batch"]["batch_id"] == transport.retest_batch_id

        # Even after the external condition "recovers", the terminal
        # observation is immutable: manual retry and startup recovery replay
        # 409/BLOCKED from durable state without querying or submitting again.
        transport.reportable = True
        transport.diagnostic_id = None
        transport.record_kind = "formal"
        transport.material_origin = "registered_resources"
        calls_before = transport.retest_calls()
        events_before = len(_verification_events(store, ref))
        retried = _http_coordinator(store, transport, current, max_polls=5).after_revoke(
            ref, reason="手工重试",
        )
        assert retried["status"] == "RETEST_BLOCKED"
        assert retried["issues"] == [f"{METRIC}:UNCERTAIN"]
        assert transport.retest_calls() == calls_before
        assert len(_verification_events(store, ref)) == events_before

        recovered = _http_coordinator(store, transport, current, max_polls=5).recover_pending()
        blocked_results = [item for item in recovered if item["status"] == "RETEST_BLOCKED"]
        assert len(blocked_results) == 1
        assert transport.retest_calls() == calls_before
        assert store.get_rollback_recovery(ref) is None
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='rollback_recovery_archive'",
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_http_failed_task_terminal_blocks_without_resubmit(tmp_path: Path) -> None:
    """A terminal failed task is incomparable; it must not be resubmitted."""
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        transport = _HttpRetestTransport()
        transport.retest_task_status = "failed"
        current = [BEFORE]
        outcome = _http_coordinator(store, transport, current, max_polls=5).after_revoke(
            ref, reason="任务终态失败",
        )
        assert outcome["status"] == "RETEST_BLOCKED", outcome
        assert outcome["issues"] == [f"{METRIC}:UNCERTAIN"]
        assert transport.retest_calls() == (1, 1, 1)
        assert store.get_rollback_recovery(ref) is None

        calls_before = transport.retest_calls()
        retry = _http_coordinator(store, transport, current, max_polls=5).after_revoke(
            ref, reason="手工重试",
        )
        assert retry["status"] == "RETEST_BLOCKED"
        assert transport.retest_calls() == calls_before
        assert store.get_rollback_recovery(ref) is None
    finally:
        conn.close()


def test_http_version_drift_blocks_submit_and_restart_after_restore_recovers(
    tmp_path: Path,
) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        transport = _HttpRetestTransport()
        current = [AFTER]  # target drifted away from the restored version
        with pytest.raises(ProposalLifecycleError, match="复测目标版本"):
            _http_coordinator(store, transport, current, max_polls=2).after_revoke(
                ref, reason="版本漂移时提交",
            )
        assert transport.create_calls == []
        events = _verification_events(store, ref)
        requests = _phase(events, "REQUEST")
        assert len(requests) == 1  # REQUEST persisted before the rejected submit
        assert _phase(events, "TASK") == []
        assert store.get_rollback_recovery(ref) is None

        current[0] = BEFORE  # restore the target to the rollback receipt version
        archived = _http_coordinator(store, transport, current, max_polls=3).after_revoke(
            ref, reason="恢复版本后重试",
        )
        assert archived["status"] == "ROLLED_BACK_ARCHIVED", archived
        assert len(transport.create_calls) == 1
        assert transport.create_calls[0][0] == requests[0].detail["request_id"]
        assert len(_phase(_verification_events(store, ref), "REQUEST")) == 1
        archive = store.get_rollback_recovery(ref)
        assert archive is not None and archive["task_id"] == transport.retest_task_id
    finally:
        conn.close()


def test_http_baseline_version_mismatch_is_rejected_before_any_submission(
    tmp_path: Path,
) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        transport = _HttpRetestTransport()
        current = [BEFORE]
        with pytest.raises(ProposalLifecycleError):
            _http_coordinator(
                store, transport, current, baseline_version="sha256:wrong-baseline",
            ).after_revoke(ref, reason="基线版本不匹配")
        assert transport.create_calls == []
        events = _verification_events(store, ref)
        assert _phase(events, "PLAN") == []
        assert _phase(events, "REQUEST") == []
        assert store.get_rollback_recovery(ref) is None
    finally:
        conn.close()


def test_report_store_provider_coordinator_restart_recovers_unknown_submission(
    tmp_path: Path,
) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "adapter.yaml").write_text("name: fixture\n", encoding="utf-8")
    (tmp_path / "scripts" / "metrics_run_adapter.py").write_text("# fixture\n", encoding="utf-8")
    current = [BEFORE]
    provider = _provider(tmp_path, current)
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        invocations: list[str] = []

        def failing_runner(out_dir: Path) -> None:
            invocations.append("fail")
            raise TimeoutError("runner unreachable")

        provider._run_metrics_runner = failing_runner  # type: ignore[method-assign]
        first = RollbackRetestCoordinator(store, provider, max_polls=1).after_revoke(
            ref, reason="首次尝试",
        )
        assert first["status"] == "RETEST_PENDING"
        assert first["task_id"] is None
        # submit attempt + one bounded lookup retry; the unknown state is
        # durable and never fans out into unbounded re-execution.
        assert invocations == ["fail", "fail"]
        events = _verification_events(store, ref)
        requests = _phase(events, "REQUEST")
        observations = _phase(events, "OBSERVATION")
        assert len(requests) == 1
        assert [event.detail["issues"] for event in observations] == [
            ["SUBMISSION_UNKNOWN"], ["RESULT_QUERY_UNKNOWN"],
        ]
        assert store.get_rollback_recovery(ref) is None

        # Process restart: a new provider instance (same ledger) and a healthy
        # local fixture runner reuse the same request id and recover once.
        restarted_provider = ReportStoreRetestProvider(
            baseline_store=tmp_path / "baseline.db", baseline_task_id=BASELINE_RUN,
            baseline_batch_id=BASELINE_BATCH, baseline_system_version=BEFORE,
            current_version=lambda: current[0], dependency_root=tmp_path,
            adapter_config=tmp_path / "adapter.yaml", base_url="http://127.0.0.1:18999",
            qa_path=tmp_path / "qa.jsonl", dataset_id=QA, dataset_version=VERSION,
            target_id=TARGET, adapter_id=ADAPTER, track="PRIVATE", metric_ids=[METRIC],
            retests_dir=tmp_path / "retests", prefix=TARGET, max_attempts=3,
        )

        def healthy_runner(out_dir: Path) -> None:
            invocations.append("ok")
            out_dir.mkdir(parents=True, exist_ok=True)
            _write_report_store(
                out_dir / "report_store.db", run_id="RUN-20261221-0001",
                batch_id="new-batch-000000000000000000000001", value=0.8492,
                finished_at=utcnow().isoformat(),
            )

        restarted_provider._run_metrics_runner = healthy_runner  # type: ignore[method-assign]
        archived = RollbackRetestCoordinator(store, restarted_provider, max_polls=3).after_revoke(
            ref, reason="重启恢复",
        )
        assert archived["status"] == "ROLLED_BACK_ARCHIVED", archived
        assert invocations == ["fail", "fail", "ok"]
        request_id = requests[0].detail["request_id"]
        archive = store.get_rollback_recovery(ref)
        assert archive is not None
        assert archive["task_id"] == restarted_provider._task_id(request_id)
        assert archive["task_id"] == archived["task_id"]
        assert archive["batch"]["batch_id"] == "new-batch-000000000000000000000001"
        assert archive["source_run_id"] == "RUN-20261221-0001"
        assert store.get_archive(ref) is None
        final_events = _verification_events(store, ref)
        assert len(_phase(final_events, "REQUEST")) == 1
        recovered_tasks = _phase(final_events, "TASK")
        assert len(recovered_tasks) == 1
        assert recovered_tasks[0].detail["task_id"] == archive["task_id"]
        assert recovered_tasks[0].detail["request_id"] == request_id
        order = {event.event_ref: index for index, event in enumerate(final_events)}
        batch_observation = next(
            event for event in _phase(final_events, "OBSERVATION")
            if event.detail["batch"] is not None
        )
        assert order[recovered_tasks[0].event_ref] < order[batch_observation.event_ref]

        replay = RollbackRetestCoordinator(store, restarted_provider, max_polls=3).after_revoke(
            ref, reason="重启后重放",
        )
        assert replay["status"] == "ROLLED_BACK_ARCHIVED" and replay["replayed"] is True
        assert invocations == ["fail", "fail", "ok"]
        assert conn.execute("SELECT count(*) FROM rollback_recovery_archive").fetchone()[0] == 1
    finally:
        conn.close()


def test_http_running_task_polls_are_bounded_and_reuse_same_request(tmp_path: Path) -> None:
    """A lost submit response followed by a still-running task stays pending
    with the same request/key and archives once the task completes."""
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        transport = _HttpRetestTransport()
        transport.create_failures = 1  # submit response lost; task id still unknown
        transport.retest_running_polls = 2
        current = [BEFORE]
        outcome = _http_coordinator(store, transport, current, max_polls=4).after_revoke(
            ref, reason="受理回包丢失且任务运行中",
        )
        assert outcome["status"] == "ROLLED_BACK_ARCHIVED", outcome
        # submit create + one re-create per lookup poll (two running, one
        # completed).  Every create uses the same key and body.
        assert transport.retest_calls() == (4, 3, 1)
        key = transport.create_calls[0][0]
        assert all(call_key == key for call_key, _ in transport.create_calls)
        assert len({json.dumps(body, sort_keys=True) for _, body in transport.create_calls}) == 1

        events = _verification_events(store, ref)
        requests = _phase(events, "REQUEST")
        tasks = _phase(events, "TASK")
        observations = _phase(events, "OBSERVATION")
        assert len(requests) == 1 and requests[0].detail["request_id"] == key
        # While the task id is still unknown to the coordinator, a running
        # lookup keeps the SUBMISSION_UNKNOWN observation (deduplicated).
        assert [event.detail["issues"] for event in observations] == [
            ["SUBMISSION_UNKNOWN"], [],
        ]
        assert len(tasks) == 1
        assert tasks[0].detail["task_id"] == transport.retest_task_id
        assert tasks[0].detail["request_id"] == key
        archive = store.get_rollback_recovery(ref)
        assert archive is not None
        assert archive["task_id"] == transport.retest_task_id
        assert archive["batch"]["batch_id"] == transport.retest_batch_id
        assert store.get_archive(ref) is None

        calls_before = transport.retest_calls()
        replay = _http_coordinator(store, transport, current, max_polls=4).after_revoke(
            ref, reason="重复",
        )
        assert replay["status"] == "ROLLED_BACK_ARCHIVED" and replay["replayed"] is True
        assert transport.retest_calls() == calls_before
    finally:
        conn.close()


def test_http_observation_outside_cycle_blocks_and_never_archives(tmp_path: Path) -> None:
    """A completed retest measured outside the locked window is not comparable."""
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        transport = _HttpRetestTransport()
        transport.retest_finished_at = utcnow() - timedelta(hours=2)
        current = [BEFORE]
        outcome = _http_coordinator(store, transport, current, max_polls=5).after_revoke(
            ref, reason="窗口外结果",
        )
        assert outcome["status"] == "RETEST_BLOCKED", outcome
        assert "MEASUREMENT_OUTSIDE_CYCLE" in outcome["issues"]
        assert outcome["task_id"] == transport.retest_task_id
        assert transport.retest_calls() == (1, 1, 1)
        assert store.get_rollback_recovery(ref) is None
        assert store.get_archive(ref) is None
        observations = _phase(_verification_events(store, ref), "OBSERVATION")
        assert len(observations) == 1
        assert "MEASUREMENT_OUTSIDE_CYCLE" in observations[0].detail["issues"]

        calls_before = transport.retest_calls()
        retry = _http_coordinator(store, transport, current, max_polls=5).after_revoke(
            ref, reason="再次手工重试",
        )
        assert retry["status"] == "RETEST_BLOCKED"
        assert "MEASUREMENT_OUTSIDE_CYCLE" in retry["issues"]
        assert transport.retest_calls() == calls_before
        assert store.get_rollback_recovery(ref) is None
    finally:
        conn.close()


def test_existing_blocked_observation_is_scoped_to_current_receipt() -> None:
    from types import SimpleNamespace

    def observation(ref: str, cycle_id: str):
        return SimpleNamespace(
            event_type="VERIFICATION", event_ref=ref, occurred_at=utcnow(),
            detail={
                "phase": "OBSERVATION", "cycle_id": cycle_id,
                "batch": {"task_id": "RETEST-blocked", "batch_id": "blocked-batch"},
                "issues": [f"{METRIC}:UNCERTAIN"],
            },
        )

    old = observation("e-old", "rollback:receipt-old")
    follow_up = observation("e-follow", "rollback:receipt-new:2")
    combined = SimpleNamespace(later_events=[old, follow_up])
    # Follow-up windows of the current receipt still count as its terminal result.
    found = RollbackRetestCoordinator._existing_blocked_observation(combined, "receipt-new")
    assert found is not None and found[0] is follow_up
    # An old receipt's terminal result never suppresses a new receipt.
    only_old = SimpleNamespace(later_events=[old])
    assert RollbackRetestCoordinator._existing_blocked_observation(only_old, "receipt-new") is None
    assert RollbackRetestCoordinator._existing_blocked_observation(only_old, "receipt-old")[0] is old
    assert RollbackRetestCoordinator._existing_blocked_observation(only_old, None)[0] is old


def test_report_store_provider_non_reportable_batch_blocks_and_never_reruns(
    tmp_path: Path,
) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "adapter.yaml").write_text("name: fixture\n", encoding="utf-8")
    (tmp_path / "scripts" / "metrics_run_adapter.py").write_text("# fixture\n", encoding="utf-8")
    current = [BEFORE]
    provider = _provider(tmp_path, current)
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied_rollback(conn, store, tmp_path)
        invocations: list[Path] = []

        def fake_runner(out_dir: Path) -> None:
            invocations.append(out_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            _write_report_store(
                out_dir / "report_store.db", run_id="RUN-20261221-0001",
                batch_id="new-batch-nonreportable-0001", value=0.8492,
                finished_at=utcnow().isoformat(), reportable=False,
            )

        provider._run_metrics_runner = fake_runner  # type: ignore[method-assign]
        outcome = RollbackRetestCoordinator(store, provider, max_polls=5).after_revoke(
            ref, reason="不可报批次",
        )
        assert outcome["status"] == "RETEST_BLOCKED", outcome
        assert any("UNCERTAIN" in issue for issue in outcome["issues"])
        assert len(invocations) == 1
        assert store.get_rollback_recovery(ref) is None
        assert store.get_archive(ref) is None

        retry = RollbackRetestCoordinator(store, provider, max_polls=5).after_revoke(
            ref, reason="手工重试",
        )
        assert retry["status"] == "RETEST_BLOCKED"
        assert len(invocations) == 1
        assert store.get_rollback_recovery(ref) is None
        record = store.get(ref)
        assert record is not None
        assert len(_phase(_verification_events(store, ref), "REQUEST")) == 1
        assert len(_phase(_verification_events(store, ref), "TASK")) == 1
    finally:
        conn.close()


# -- post-apply gain observation (real coordinator, fake provider) -----------------


class _GainProvider(_Provider):
    """Fake real provider that returns one unique comparable batch per cycle."""

    def __init__(self, observed_value: float) -> None:
        super().__init__()
        self.observed_value = observed_value
        self.ready = True

    def lookup(self, request: VerificationRequest):
        self.lookup_calls += 1
        return _batch(
            task_id=request.task_id,
            batch_id=f"new-real-batch-{request.binding.cycle_id}",
            version=request.system_version,
            measured_at=utcnow() + timedelta(microseconds=self.lookup_calls),
            value=self.observed_value,
            request=request,
            run_id="RUN-20261220-0002",
        )


def _gain_policy() -> VerificationGainPolicy:
    return VerificationGainPolicy(
        thresholds=(GainThreshold(metric_id=METRIC, direction="increase", min_delta=0.01),),
        observation_periods=2,
    )


@pytest.mark.parametrize(
    ("observed_value", "expected_status", "expected_verdict"),
    [(0.8492, "EXPIRED", "falsified"), (0.90, "CONFIRMED", "gain_confirmed")],
)
def test_gain_observation_runs_two_real_cycles_and_archives(
    tmp_path: Path, observed_value: float, expected_status: str, expected_verdict: str,
) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied(conn, store, tmp_path)
        provider = _GainProvider(observed_value)
        coordinator = RollbackRetestCoordinator(
            store, provider, gain_policy=_gain_policy(),
            gain_period=timedelta(seconds=0.7), gain_actor_id="scheduler",
        )

        first = coordinator.start_gain_observation(ref)
        assert first["state"] == "PENDING"
        assert first["status"] == "VERIFYING"
        assert len(first["cycles"]) == 2
        assert len(first["observations"]) == 1
        assert store.get(ref).status is ProposalStatus.VERIFYING

        time.sleep(0.8)
        second = coordinator.advance_gain_observation(ref)
        assert second["state"] == "PENDING"
        assert len(second["observations"]) == 2
        assert store.get(ref).status is ProposalStatus.VERIFYING

        time.sleep(0.8)
        final = coordinator.advance_gain_observation(ref)
        assert final["state"] == "ARCHIVED"
        assert final["status"] == expected_status
        archive = final["archive"]
        assert archive["verdict"] == expected_status
        assert archive["decision_kind"] == "AUTO_GAIN"
        assert len(archive["comparisons"]) == 2
        assert all(not item["passed"] for item in archive["comparisons"]) is (
            expected_status == "EXPIRED"
        )

        record = store.get(ref)
        assert record is not None
        assert record.status.value == expected_status
        assert record.rollback_status.value == "NOT_REQUIRED"
        assert provider.submit_calls == 2
        row = conn.execute(
            "SELECT verdict FROM evolution_archive WHERE proposal_id = "
            "(SELECT id FROM change_request WHERE chg_code = ?)", (ref,),
        ).fetchone()
        assert row is not None and row[0] == expected_verdict
        assert store.get_rollback_recovery(ref) is None
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='rollback_recovery_archive'"
        ).fetchone()[0] == 0

        # Scheduler replay is idempotent: no extra provider call or archive row.
        replay = coordinator.advance_gain_observation(ref)
        assert replay["state"] == "ARCHIVED"
        assert provider.submit_calls == 2
        assert conn.execute("SELECT count(*) FROM evolution_archive").fetchone()[0] == 1
    finally:
        conn.close()


def test_gain_start_without_policy_fails_closed_before_locking_plan(tmp_path: Path) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied(conn, store, tmp_path)
        provider = _GainProvider(0.9)
        coordinator = RollbackRetestCoordinator(
            store, provider, gain_period=timedelta(seconds=0.7), gain_actor_id="scheduler",
        )
        with pytest.raises(ProposalLifecycleError) as caught:
            coordinator.start_gain_observation(ref)
        assert caught.value.error_code == "VERIFICATION_GAIN_POLICY_REQUIRED"
        phases = [
            (event.detail or {}).get("phase")
            for event in store.get(ref).later_events
            if event.event_type == "VERIFICATION"
        ]
        assert "PLAN" not in phases
        assert "START" not in phases
        assert store.get_archive(ref) is None
        assert provider.submit_calls == 0
    finally:
        conn.close()


def test_gain_start_rejects_rolled_back_proposal(tmp_path: Path) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _rollback_ref = _seed_applied_rollback(conn, store, tmp_path)
        provider = _GainProvider(0.9)
        coordinator = RollbackRetestCoordinator(
            store, provider, gain_policy=_gain_policy(),
            gain_period=timedelta(seconds=0.7), gain_actor_id="scheduler",
        )
        with pytest.raises(ProposalLifecycleError) as caught:
            coordinator.start_gain_observation(ref)
        assert caught.value.error_code == "CHANGE_ROLLBACK_STARTED"
        assert provider.submit_calls == 0
        assert store.get_archive(ref) is None
    finally:
        conn.close()


def test_manual_gain_verdict_archives_after_two_closed_cycles(tmp_path: Path) -> None:
    conn, store, _ = _formal(tmp_path)
    try:
        ref, _ = _seed_applied(conn, store, tmp_path)
        provider = _GainProvider(0.90)
        coordinator = RollbackRetestCoordinator(
            store, provider, gain_policy=_gain_policy(),
            gain_period=timedelta(seconds=0.7), gain_actor_id="scheduler",
        )
        first = coordinator.start_gain_observation(ref)
        assert first["state"] == "PENDING"
        time.sleep(0.8)
        # Drive the second cycle without the automatic verdict hook, as a
        # caller that wants an authorized human verdict would.
        completed = coordinator.verification.advance_cycles(
            ref, actor_id="scheduler", period=timedelta(seconds=0.7),
        )
        coordinator._persist()
        if not completed:
            time.sleep(0.8)
            completed = coordinator.verification.advance_cycles(
                ref, actor_id="scheduler", period=timedelta(seconds=0.7),
            )
            coordinator._persist()
        assert completed is True
        assert store.get_archive(ref) is None

        result = coordinator.record_gain_verdict(
            ref, actor_id="scheduler", verdict="CONFIRMED",
            reason="manual reviewer accepts the two closed comparable cycles",
        )
        assert result["state"] == "ARCHIVED"
        assert result["archive"]["verdict"] == "CONFIRMED"
        assert store.get(ref).status is ProposalStatus.CONFIRMED
        assert store.get_archive(ref) is not None
        # Different verdict on an already archived proposal is a conflict.
        with pytest.raises(ProposalLifecycleError) as caught:
            coordinator.record_gain_verdict(
                ref, actor_id="scheduler", verdict="EXPIRED", reason="conflicting manual verdict",
            )
        assert caught.value.error_code == "VERIFICATION_VERDICT_CONFLICT"
        assert conn.execute("SELECT count(*) FROM evolution_archive").fetchone()[0] == 1
    finally:
        conn.close()
