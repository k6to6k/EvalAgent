"""W3: automatic rollback retest, recovery archive and restart idempotency."""
from __future__ import annotations

from contextlib import closing
from datetime import timedelta
from pathlib import Path
import sqlite3

import pytest

from openkb_eval.agent_core.models import (
    ChangeContent, ChangeProposal, DatasetRef, EvidenceRef, EvidenceSource,
    MetricResultStatus, ProposalStatus, ProposalType, RiskLevel,
)
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore
from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL
from openkb_eval.evolve.proposal_lifecycle import (
    ApprovalDecision, ImplementationReceipt, ProposalLifecycleService, RollbackReceipt,
)
from openkb_eval.evolve.proposal_store import ProposalSubmission
from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider
from openkb_eval.evolve.rollback_retest import RollbackRetestCoordinator
from openkb_eval.evolve.verification_metric import (
    VerificationMetricBatch, VerificationMetricResult, VerificationRequest, VerificationScope,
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
                       "trigger_level": "T2", "material_origin": None},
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
