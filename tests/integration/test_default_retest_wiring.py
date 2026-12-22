"""Default real rollback-retest wiring for the unified ``serve_agent`` entry.

Everything here is offline.  The default configuration is only constructed
(never called), and the apply -> revoke flow replaces the metric service with
an in-memory transport double.  No test mutates the real
``results/wiki_retrieval_config.json`` or contacts a live service.
"""
from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

_WORKTREE = Path(__file__).resolve().parents[2]
for _entry in (_WORKTREE / "src", _WORKTREE):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import serve_agent  # noqa: E402
from openkb_eval.agent_core.models import (  # noqa: E402
    ChangeContent,
    ChangeProposal,
    EvidenceRef,
    EvidenceSource,
    ProposalType,
    RiskLevel,
)
from openkb_eval.evolve.context import utcnow  # noqa: E402
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore  # noqa: E402
from openkb_eval.evolve.management.common import RequestMeta  # noqa: E402
from openkb_eval.evolve.proposal_store import ProposalSubmission  # noqa: E402
from openkb_eval.evolve.retrieval_config_executor import RetrievalConfigExecutor  # noqa: E402
from openkb_eval.evolve.rollback_retest import (  # noqa: E402
    HttpRollbackRetestProvider,
    RollbackRetestCoordinator,
)
from openkb_eval.evolve.tools.metric_http import build_http_retest_coordinator  # noqa: E402
from openkb_eval.evolve.verification_metric import VerificationRequest  # noqa: E402

TARGET_ID = "wiki_zh"
ADAPTER_ID = "openkb-probe"
# A latest main (6ad2dd6) re-baselined config/retest.wiki.json to these IDs;
# this test previously pinned the pre-merge A baseline task_522.../43c1....
BASELINE_TASK_ID = "task_2663a3f64f25484fad1efd7329f50604"
BASELINE_BATCH_ID = "a483750140ee45fb8432f37a69d4507e"
BASELINE_DIGEST = (
    "sha256:66fd36f8cb6523ee4e44f49127eb4710e36a3d7b3f460934dc0d1520ba424304"
)
RETEST_TASK_ID = "task_retest_default_wiring"
RETEST_BATCH_ID = "batch_retest_default_wiring"
INITIAL_STATE = {
    "multi_hop_mode": "single_shot",
    "per_doc_dedup": False,
    "query_decomposition": False,
    "rerank_enabled": False,
    "retrieve_top_k": 5,
}


# --------------------------------------------------------------------- fixtures


def _write_target(root: Path) -> Path:
    """Create an isolated retrieval target with the real initial state."""
    path = root / "results" / "wiki_retrieval_config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(INITIAL_STATE, ensure_ascii=False), encoding="utf-8")
    return path


def _write_retest_config(
    root: Path,
    *,
    baseline_version: str,
    baseline_task_id: str = BASELINE_TASK_ID,
    baseline_batch_id: str = BASELINE_BATCH_ID,
    current_version: Any = None,
) -> Path:
    """Write a temp HTTP retest config anchored at ``root``.

    The retrieval target path is deliberately relative (``results/...``) so the
    test exercises the same project-root anchoring as the shipped config.
    """
    path = root / "config" / "retest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    config = {
        "kind": "http",
        "base_url": "http://127.0.0.1:8782/api/v1",
        "token_env": "OPENKB_EVALAGENT_METRIC_TOKEN",
        "timeout_s": 30,
        "target_id": TARGET_ID,
        "adapter_id": ADAPTER_ID,
        "track": "PRIVATE",
        "dataset_id": "QA-D3",
        "dataset_version": "wiki-v1",
        "sampling_ref": "all",
        "metric_ids": ["recall_multi_hop"],
        "level": "T2",
        "baseline_task_id": baseline_task_id,
        "baseline_batch_id": baseline_batch_id,
        "baseline_version": baseline_version,
        "current_version": current_version or {
            "kind": "retrieval_config",
            "path": "results/wiki_retrieval_config.json",
            "target_id": TARGET_ID,
        },
        "offline_replay": False,
        "window_s": 3600,
        "max_polls": 10,
    }
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _target_state(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _meta(user: str) -> RequestMeta:
    return RequestMeta(user=user, role="operator")


def _submission(proposal_id: str) -> ProposalSubmission:
    return ProposalSubmission(
        run_id="RUN-DEFAULT-RETEST",
        round=1,
        target_id=TARGET_ID,
        recipe_id="RCP-DEFAULT-RETEST",
        is_mock=False,
        proposal=ChangeProposal(
            proposal_id=proposal_id,
            incident_ref="INC-DEFAULT-RETEST",
            attribution_ref="ATTR-DEFAULT-RETEST",
            proposal_type=ProposalType.RETRIEVAL_CONFIG,
            target_component=f"{TARGET_ID}.retrieval",
            change_content=ChangeContent(
                before={"retrieve_top_k": 5}, after={"retrieve_top_k": 20},
            ),
            rationale="default retest wiring contract: retrieve_top_k change",
            evidence_chain=["EV-01"],
            expected_gain="controlled retrieval parameter change",
            rollback_plan="restore the previous retrieval configuration",
            risk_level=RiskLevel.HIGH,
        ),
        evidence=(
            EvidenceRef(
                evidence_id="EV-01",
                source=EvidenceSource.METRIC_RESULT,
                locator="report-store://default-retest-wiring",
                supports="isolated default-retest contract fixture",
                produced_by_step=1,
                is_mock=False,
            ),
        ),
    )


def _seed(service: Any, evidence_dir: Path, submissions: list[ProposalSubmission]) -> list[str]:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    conn = service.connection
    with conn:
        conn.execute(
            "INSERT INTO event(event_code, metric_code, metric_value, target_value, "
            "breach_value, breach_desc, level, created_at) VALUES "
            "('EVENT-DR', 'recall_multi_hop', 0.0952, 0.5, 0.4048, 'contract', 'T2', '2026-12-21')",
        )
        event_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO evolution_loop(loop_code, event_id, level, trigger_desc, started_at) "
            "VALUES ('LOOP-DR', ?, 'T2', 'contract', '2026-12-21')",
            (event_id,),
        )
        loop_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO attribution_record(attribution_code, event_id, loop_id, status, "
            "root_cause_class, hypothesis, created_at) VALUES "
            "('ATTR-DR', ?, ?, 'SUFFICIENT_EVIDENCE', 'CONFIG', 'contract', '2026-12-21')",
            (event_id, loop_id),
        )
        attribution_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO evidence(evidence_code, evidence_type, title, detail, created_at) "
            "VALUES ('FORMAL-r1-EV-01', 'metric', 'contract', 'contract', '2026-12-21')",
        )
    store = FormalProposalStore(conn, payload_root=evidence_dir)
    store.save_drafts(
        loop_id, attribution_id, submissions, evidence_codes={"EV-01": "FORMAL-r1-EV-01"},
    )
    results = store.enqueue(submissions)
    assert all(result.record is not None for result in results)
    conn.commit()
    return [result.record.proposal_ref for result in results if result.record is not None]


def _approve_and_apply(service: Any, ref: str) -> None:
    first = service.approve_change_request(
        ref, {"note": "reviewer_a approves"}, _meta("reviewer_a"),
    ).body["data"]
    assert first["status"] == "partially_approved"
    second = service.approve_change_request(
        ref, {"note": "reviewer_b co-signs"}, _meta("reviewer_b"),
    ).body["data"]
    assert second["status"] == "APPLIED"


def _implementation_receipt(service: Any, ref: str) -> dict[str, Any]:
    record = service._formal_store.get(ref)
    assert record is not None
    for event in reversed(record.later_events):
        receipt = (event.detail or {}).get("receipt")
        if event.event_type == "IMPLEMENTATION" and isinstance(receipt, dict):
            return receipt
    raise AssertionError("applied proposal has no implementation receipt")


def _revoke(service: Any, ref: str) -> dict[str, Any]:
    return service.revoke_change_request(
        ref, {"reason": "restore retrieval configuration"}, _meta("reviewer_b"),
    ).body["data"]


# ------------------------------------------------------------------- HTTP double


class _FakeMetricTransport:
    """In-memory VerificationTransport double with a formal baseline/retest."""

    def __init__(self, *, baseline_version: str) -> None:
        self.baseline_version = baseline_version
        self.baseline_finished_at = (utcnow() - timedelta(days=1)).isoformat()
        self.retest_finished_at: str | None = None
        self.created: list[dict[str, Any]] = []
        self.detail_tasks: list[str] = []
        self.result_queries: list[dict[str, str]] = []

    def create(self, body: dict[str, Any], key: str) -> str:
        self.created.append({"body": json.loads(json.dumps(body)), "key": key})
        self.retest_finished_at = utcnow().isoformat()
        return RETEST_TASK_ID

    def _task_reply(self, task_id: str, finished_at: str) -> dict[str, Any]:
        return {
            "task": {
                "id": task_id,
                "adapter_id": ADAPTER_ID,
                "tested_system": TARGET_ID,
                "dataset_ids": ["QA-D3"],
                "trigger_level": "T2",
                "status": "completed",
                "finished_at": finished_at,
            },
            "metrics": [
                {
                    "metric_id": "multihop_recall",
                    "metric_run_id": "recall_multi_hop:QA-D3",
                    "dataset_ids": ["QA-D3"],
                },
            ],
        }

    def detail(self, task_id: str) -> dict[str, Any]:
        self.detail_tasks.append(task_id)
        if task_id == BASELINE_TASK_ID:
            return self._task_reply(task_id, self.baseline_finished_at)
        if task_id == RETEST_TASK_ID:
            assert self.retest_finished_at is not None
            return self._task_reply(task_id, self.retest_finished_at)
        raise AssertionError(f"unexpected metric task: {task_id}")

    def result(self, code: str, query: dict[str, str]) -> dict[str, Any]:
        assert code == "recall_multi_hop"
        self.result_queries.append(dict(query))
        task_id = query["task_id"]
        if task_id == BASELINE_TASK_ID:
            batch_id = BASELINE_BATCH_ID
        elif task_id == RETEST_TASK_ID:
            batch_id = RETEST_BATCH_ID
        else:
            raise AssertionError(f"unexpected metric task: {task_id}")
        return {
            "metric_id": "multihop_recall",
            "metric_run_id": "recall_multi_hop:QA-D3",
            "task_id": task_id,
            "batch_id": batch_id,
            "diagnostic_id": None,
            "adapter_id": ADAPTER_ID,
            "tested_system": TARGET_ID,
            "track": "PRIVATE",
            "status": "observation",
            "reason": None,
            "value": 0.09523809523809523,
            "unit": "ratio",
            "sample": {"valid_count": 21, "total_count": 21},
            "confidence_interval": {"lower": 0.0, "upper": 0.23809523809523808},
            "coverage": {"complete": True, "selected_count": 21},
            "qualification": {"reportable": True, "reason": None},
            "record_kind": "formal",
            "provenance": {
                "trigger_level": "T2",
                "registry_version": "registry-v1",
                "scoring_version": "policy-v1",
                "material_origin": "registered_resources",
                "system_version": self.baseline_version,
            },
            "datasets": [
                {
                    "dataset_id": "QA-D3",
                    "version": "wiki-v1",
                    "sampling_strategy": "all",
                    "selected_count": 21,
                },
            ],
        }


# ------------------------------------------------------------------------ tests


def test_default_build_service_mounts_http_coordinator_without_outbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    outbound: list[tuple[Any, ...]] = []

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        outbound.append(args)
        raise AssertionError("building/starting the service must not call the metric service")

    monkeypatch.setattr(httpx.Client, "request", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)

    service = serve_agent.build_service(tmp_path / "mgmt.sqlite")
    coordinator = service._retest_coordinator
    try:
        assert isinstance(coordinator, RollbackRetestCoordinator)
        provider = coordinator.provider
        assert isinstance(provider, HttpRollbackRetestProvider)
        assert (provider.baseline_task_id, provider.baseline_batch_id) == (
            BASELINE_TASK_ID, BASELINE_BATCH_ID,
        )
        metric = provider.metric
        assert metric.scope.target_id == TARGET_ID
        assert metric.scope.adapter_id == ADAPTER_ID
        assert metric.scope.track == "PRIVATE"
        assert metric.scope.sampling_ref == "all"
        assert [
            (item.dataset_id, item.dataset_version) for item in metric.scope.datasets
        ] == [("QA-D3", "wiki-v1")]
        assert metric.metric_ids == ("recall_multi_hop",)
        assert metric.level.value == "T2"
        assert metric.offline_replay is False
        assert metric.baseline_version(BASELINE_TASK_ID, BASELINE_BATCH_ID) == BASELINE_DIGEST
        assert metric.current_version() == BASELINE_DIGEST
        assert metric.transport.timeout_s == 30.0
        assert str(metric.transport.client.base_url) == "http://127.0.0.1:8782/api/v1/"
        assert metric.transport.client.follow_redirects is False
        assert metric.transport.client.trust_env is False
        assert coordinator.metric_ids == ("recall_multi_hop",)
        assert coordinator.window == timedelta(seconds=3600)
        assert coordinator.max_polls == 10
        assert outbound == []

        # Startup recovery is local-only; a fresh DB yields no work and no call.
        assert serve_agent.recover_on_startup(service) == []
        assert outbound == []
    finally:
        if coordinator is not None:
            coordinator.provider.metric.transport.client.close()
        service.close()


def test_default_retest_config_is_secret_free_and_locks_real_a_baseline() -> None:
    path = _WORKTREE / "config" / "retest.wiki.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["kind"] == "http"
    assert config["base_url"] == "http://127.0.0.1:8782/api/v1"
    assert config["token_env"] == "OPENKB_EVALAGENT_METRIC_TOKEN"
    assert config["target_id"] == TARGET_ID
    assert config["adapter_id"] == ADAPTER_ID
    assert config["track"] == "PRIVATE"
    assert config["dataset_id"] == "QA-D3"
    assert config["dataset_version"] == "wiki-v1"
    assert config["sampling_ref"] == "all"
    assert config["metric_ids"] == ["recall_multi_hop"]
    assert config["level"] == "T2"
    assert config["baseline_task_id"] == BASELINE_TASK_ID
    assert config["baseline_batch_id"] == BASELINE_BATCH_ID
    assert config["baseline_version"] == BASELINE_DIGEST
    assert config["current_version"] == {
        "kind": "retrieval_config",
        "path": "results/wiki_retrieval_config.json",
        "target_id": TARGET_ID,
    }
    assert config["offline_replay"] is False

    real_target = _WORKTREE / "results" / "wiki_retrieval_config.json"
    actual = RetrievalConfigExecutor(real_target, target_id=TARGET_ID).current_version()
    assert actual == BASELINE_DIGEST
    assert config["baseline_version"] == actual

    # The config references an environment variable, never a credential value.
    assert not any(
        key in config
        for key in ("token", "secret", "password", "api_key", "authorization", "bearer")
    )
    assert "Bearer " not in json.dumps(config)
    assert "OPENKB_EVALAGENT_METRIC_TOKEN" in json.dumps(config)


def test_dynamic_current_version_tracks_target_while_baseline_stays_fixed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "dynamic"
    target = _write_target(root)
    before = RetrievalConfigExecutor(target, target_id=TARGET_ID).current_version()
    assert before == BASELINE_DIGEST
    config_path = _write_retest_config(root, baseline_version=before)
    coordinator = build_http_retest_coordinator(object(), config_path)
    metric = coordinator.provider.metric
    try:
        assert metric.current_version() == before
        assert metric.baseline_version(BASELINE_TASK_ID, BASELINE_BATCH_ID) == before

        changed = {**INITIAL_STATE, "retrieve_top_k": 20}
        target.write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
        after = RetrievalConfigExecutor(target, target_id=TARGET_ID).current_version()
        assert after != before
        assert metric.current_version() == after
        # Applying a change must never move the locked baseline digest.
        assert metric.baseline_version(BASELINE_TASK_ID, BASELINE_BATCH_ID) == before

        target.write_text(json.dumps(INITIAL_STATE, ensure_ascii=False), encoding="utf-8")
        assert metric.current_version() == before
    finally:
        metric.transport.client.close()


def test_http_retest_config_keeps_static_versions_compatible(tmp_path: Path) -> None:
    base = {
        "kind": "http",
        "base_url": "http://127.0.0.1:8782/api/v1",
        "target_id": TARGET_ID,
        "adapter_id": ADAPTER_ID,
        "track": "PRIVATE",
        "dataset_id": "QA-D3",
        "dataset_version": "wiki-v1",
        "metric_ids": ["recall_multi_hop"],
        "baseline_task_id": BASELINE_TASK_ID,
        "baseline_batch_id": BASELINE_BATCH_ID,
    }
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({
        **base,
        "baseline_version": "sha256:before",
        "current_version": "sha256:after",
    }), encoding="utf-8")
    coordinator = build_http_retest_coordinator(object(), legacy)
    metric = coordinator.provider.metric
    try:
        assert metric.baseline_version(BASELINE_TASK_ID, BASELINE_BATCH_ID) == "sha256:before"
        assert metric.current_version() == "sha256:after"
    finally:
        metric.transport.client.close()

    # Omitting the version fields keeps the historical v1/v2 defaults.
    omitted = tmp_path / "omitted.json"
    omitted.write_text(json.dumps(base), encoding="utf-8")
    coordinator = build_http_retest_coordinator(object(), omitted)
    metric = coordinator.provider.metric
    try:
        assert metric.baseline_version(BASELINE_TASK_ID, BASELINE_BATCH_ID) == "v1"
        assert metric.current_version() == "v2"
    finally:
        metric.transport.client.close()


def test_missing_default_keeps_not_configured_and_explicit_path_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(serve_agent, "DEFAULT_RETEST_CONFIG", tmp_path / "absent-retest.json")
    service = serve_agent.build_service(tmp_path / "missing_default.sqlite")
    try:
        assert service._retest_coordinator is None
    finally:
        service.close()

    root = tmp_path / "explicit"
    target = _write_target(root)
    before = RetrievalConfigExecutor(target, target_id=TARGET_ID).current_version()
    config_path = _write_retest_config(
        root, baseline_version=before,
        baseline_task_id="task_explicit_override", baseline_batch_id="batch_explicit_override",
    )
    service = serve_agent.build_service(tmp_path / "explicit.sqlite", retest_config=config_path)
    coordinator = service._retest_coordinator
    try:
        assert isinstance(coordinator, RollbackRetestCoordinator)
        assert isinstance(coordinator.provider, HttpRollbackRetestProvider)
        assert coordinator.provider.baseline_task_id == "task_explicit_override"
        assert coordinator.provider.baseline_batch_id == "batch_explicit_override"
        assert coordinator.provider.metric.current_version() == before
    finally:
        if coordinator is not None:
            coordinator.provider.metric.transport.client.close()
        service.close()


def test_apply_then_revoke_submits_restored_before_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "rollback"
    target = _write_target(root)
    before = RetrievalConfigExecutor(target, target_id=TARGET_ID).current_version()
    config_path = _write_retest_config(root, baseline_version=before)
    monkeypatch.setattr(serve_agent, "RETRIEVAL_CONFIG", target)
    monkeypatch.setattr(serve_agent, "CALIBRATION", root / "calibration.json")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the in-memory transport must be the only metric client")

    monkeypatch.setattr(httpx.Client, "request", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)

    service = serve_agent.build_service(root / "mgmt.sqlite", retest_config=config_path)
    coordinator = service._retest_coordinator
    client = None
    try:
        assert isinstance(coordinator, RollbackRetestCoordinator)
        provider = coordinator.provider
        assert isinstance(provider, HttpRollbackRetestProvider)
        client = provider.metric.transport.client
        transport = _FakeMetricTransport(baseline_version=before)
        provider.metric.transport = transport  # type: ignore[assignment]

        ref = _seed(
            service, root / "evidence", [_submission("PROP-DEFAULT-RETEST-DYNAMIC")],
        )[0]
        _approve_and_apply(service, ref)

        receipt = _implementation_receipt(service, ref)
        before_version = receipt["before_version"]
        after_version = receipt["after_version"]
        assert before_version == before
        assert after_version != before_version
        assert RetrievalConfigExecutor(target, target_id=TARGET_ID).current_version() == after_version
        # The dynamic reader follows the applied config; the baseline stays fixed.
        assert provider.metric.current_version() == after_version
        assert provider.metric.baseline_version(BASELINE_TASK_ID, BASELINE_BATCH_ID) == before_version
        assert _target_state(target) == {**INITIAL_STATE, "retrieve_top_k": 20}

        submitted: list[VerificationRequest] = []
        versions_at_submit: list[str] = []
        original_submit = provider.submit

        def capture_submit(request: VerificationRequest) -> str | None:
            submitted.append(request.model_copy(deep=True))
            versions_at_submit.append(provider.metric.current_version())
            return original_submit(request)

        looked_up_versions: list[str] = []
        original_lookup = provider.lookup

        def capture_lookup(request: VerificationRequest) -> Any:
            looked_up_versions.append(request.system_version)
            return original_lookup(request)

        provider.submit = capture_submit  # type: ignore[method-assign]
        provider.lookup = capture_lookup  # type: ignore[method-assign]

        revoked = _revoke(service, ref)
        assert revoked["status"] == "SUCCEEDED"
        assert revoked["replayed"] is False
        assert revoked["retest_state"] == "ARCHIVED"
        assert revoked["retest_error"] is None
        assert revoked["retest"]["status"] == "ROLLED_BACK_ARCHIVED"
        assert _target_state(target) == INITIAL_STATE
        assert RetrievalConfigExecutor(target, target_id=TARGET_ID).current_version() == before_version

        assert len(submitted) == 1
        request = submitted[0]
        assert request.system_version == before_version
        assert request.system_version != after_version
        assert versions_at_submit == [before_version]
        assert list(set(looked_up_versions)) == [before_version]
        assert request.source_task_id == BASELINE_TASK_ID
        assert request.source_batch_id == BASELINE_BATCH_ID
        assert request.metric_versions == {"recall_multi_hop": "registry-v1:policy-v1"}
        assert request.scope.target_id == TARGET_ID
        assert request.scope.adapter_id == ADAPTER_ID
        assert request.scope.track == "PRIVATE"
        assert [(d.dataset_id, d.dataset_version) for d in request.scope.datasets] == [
            ("QA-D3", "wiki-v1"),
        ]
        assert request.is_mock is False

        assert len(transport.created) == 1
        created = transport.created[0]
        assert created["key"].startswith("retest:")
        body = created["body"]
        assert body["adapter_id"] == ADAPTER_ID
        assert body["dataset_ids"] == ["QA-D3"]
        assert body["dataset_versions"] == {"QA-D3": "wiki-v1"}
        assert body["metric_ids"] == ["recall_multi_hop"]
        assert body["trigger_level"] == "T2"
        assert body["sampling"] == {"strategy": "all"}
        assert {query["task_id"] for query in transport.result_queries} == {
            BASELINE_TASK_ID, RETEST_TASK_ID,
        }

        archive = service._formal_store.get_rollback_recovery(ref)
        assert archive is not None
        assert archive["verdict"] == "recovery_verified"
        assert archive["kind"] == "rollback_recovery_not_gain"
        assert archive["task_id"] == RETEST_TASK_ID
        assert archive["batch"]["task_id"] == RETEST_TASK_ID
        assert archive["batch"]["batch_id"] == RETEST_BATCH_ID
        assert archive["batch"]["system_version"] == before_version
        assert service._formal_store.get_archive(ref) is None
    finally:
        if client is not None:
            client.close()
        service.close()


def test_startup_does_not_resume_pending_retest_over_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "startup"
    target = _write_target(root)
    before = RetrievalConfigExecutor(target, target_id=TARGET_ID).current_version()
    config_path = _write_retest_config(root, baseline_version=before)
    monkeypatch.setattr(serve_agent, "RETRIEVAL_CONFIG", target)
    monkeypatch.setattr(serve_agent, "CALIBRATION", root / "calibration.json")

    service = serve_agent.build_service(root / "mgmt.sqlite", retest_config=config_path)
    coordinator = service._retest_coordinator
    try:
        assert isinstance(coordinator, RollbackRetestCoordinator)
        # Simulate a rollback recorded before the real retest provider was enabled.
        service._retest_coordinator = None
        ref = _seed(
            service, root / "evidence", [_submission("PROP-DEFAULT-RETEST-STARTUP")],
        )[0]
        _approve_and_apply(service, ref)
        revoked = _revoke(service, ref)
        assert revoked["status"] == "SUCCEEDED"
        assert revoked["retest_state"] == "NOT_CONFIGURED"
        assert revoked["retest"] is None
        assert _target_state(target) == INITIAL_STATE
        assert service._formal_store.get_rollback_recovery(ref) is None
    finally:
        if isinstance(coordinator, RollbackRetestCoordinator):
            coordinator.provider.metric.transport.client.close()
        service.close()

    outbound: list[tuple[Any, ...]] = []

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        outbound.append(args)
        raise AssertionError("startup recovery must not contact the metric service")

    monkeypatch.setattr(httpx.Client, "request", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)
    reopened = serve_agent.build_service(root / "mgmt.sqlite", retest_config=config_path)
    coordinator = reopened._retest_coordinator
    try:
        assert isinstance(coordinator, RollbackRetestCoordinator)
        assert serve_agent.recover_on_startup(reopened) == []
        assert outbound == []
        assert reopened._formal_store.get_rollback_recovery(ref) is None
        assert _target_state(target) == INITIAL_STATE
        assert reopened._formal_store.get(ref) is not None
    finally:
        if isinstance(coordinator, RollbackRetestCoordinator):
            coordinator.provider.metric.transport.client.close()
        reopened.close()
