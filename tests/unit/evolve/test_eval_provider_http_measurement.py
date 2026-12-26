"""Unit tests for EvalProviderHttpMeasurementProvider (8901 serial HTTP executor)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from openkb_eval.evolve.company_shared_sync import (
    check_shared_batch_comparability,
    init_empty_v13_shared_db,
    sync_report_store_with_corpus_fingerprint,
)
from openkb_eval.evolve.eval_provider_http_measurement import (
    EvalProviderHttpMeasurementProvider,
    is_loopback_host,
    is_tailnet_host,
    resolve_proxy_for_url,
)
from openkb_eval.evolve.fresh_measurement import FreshMeasurementService
from openkb_eval.evolve.management.common import ApiError, RequestMeta
from openkb_eval.evolve.management.service import ManagementService


def _make_baseline_fixture(tmp_path: Path) -> dict[str, Any]:
    qa_path = tmp_path / "qa.jsonl"
    qa_rows = [
        json.dumps({"case_id": f"QA-D1-{i:03d}", "question": f"保险问题 {i}", "gold_doc_ids": [f"doc-{i}"]}, ensure_ascii=False)
        for i in range(1, 120)
    ]
    qa_path.write_text("\n".join(qa_rows) + "\n", encoding="utf-8")
    ds_version = sha256(qa_path.read_bytes()).hexdigest()[:16]

    baseline_store = tmp_path / "baseline_report_store.db"
    baseline_batch_id = "11dadfa2a1324bb387b3d7be9dad9dea"
    baseline_run_id = "RUN-20261224-0001"
    payload = {
        "batch_id": baseline_batch_id,
        "scope": {
            "task_id": "fastgpt_company_insurance",
            "adapter_id": "fg_whitebox_company",
            "tested_system": "fastgpt_company_insurance",
            "track": "PUBLIC",
            "question_source": None,
        },
        "diagnostic_id": None,
        "status": "completed",
        "capability": {"mode": "whitebox", "probe_version": "1.0.0", "probes": ["audit", "query", "retrieve"]},
        "results": [
            {
                "metric_id": "recall_in_domain",
                "name": "同域召回",
                "task_id": "fastgpt_company_insurance",
                "adapter_id": "fg_whitebox_company",
                "tested_system": "fastgpt_company_insurance",
                "track": "PUBLIC",
                "value": 0.34729879131139635,
                "unit": "ratio",
                "status": "observation",
                "reason": "有效样本不足200，不出灯",
                "confidence_interval": {"level": 0.95, "lower": 0.2832, "upper": 0.4136, "method": "percentile_bootstrap_95"},
                "sample": {"valid_count": 119, "total_count": 119, "excluded_count": 0},
                "presentation": {"minimum_samples_for_lights": 200, "eligible_by_sample_size": False, "policy_version": "result-policy-v2"},
                "qualification": {"reportable": True, "reason": None},
                "provenance": {
                    "dataset_versions": {"QA-D1": ds_version},
                    "probe_version": "1.0.0",
                    "scoring_version": "result-policy-v2",
                    "registry_version": "reg-v1",
                    "trigger_level": "T0",
                    "material_origin": "registered_resources",
                },
                "coverage": {"selected_count": 119, "successful_probe_count": 119, "counted_count": 119, "probe_coverage": 1.0, "complete": True},
                "target": {"operator": "at_least", "value": 0.9, "label": "同域 recall@5 目标线", "unit": "ratio"},
                "record_kind": "formal",
                "batch_id": baseline_batch_id,
                "metric_run_id": "recall_in_domain:QA-D1",
                "diagnostic_id": None,
                "datasets": [{"dataset_id": "QA-D1", "version": ds_version, "sampling_strategy": "all", "selected_count": 119}],
                "evidence_refs": [f"ev-{i:03d}" for i in range(1, 120)],
            }
        ],
        "evidence": [
            {
                "evidence_id": f"ev-{i:03d}",
                "dataset_id": "QA-D1",
                "probe": "retrieve",
                "k": 5,
                "attempts": 1,
                "error_codes": [],
                "payload_digest": sha256(f"base:ev-{i:03d}".encode()).hexdigest(),
            }
            for i in range(1, 120)
        ],
        "started_at": "2026-12-24T14:00:00+00:00",
        "finished_at": "2026-12-24T14:01:00+00:00",
    }
    with closing(sqlite3.connect(str(baseline_store))) as conn:
        conn.executescript(
            "CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL);"
            "CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL);"
            "CREATE TABLE eval_evidence (evidence_id TEXT PRIMARY KEY, payload TEXT NOT NULL);"
        )
        conn.execute(
            "INSERT INTO eval_batches VALUES (?, ?, ?)",
            (baseline_batch_id, "fastgpt_company_insurance", json.dumps(payload, ensure_ascii=False)),
        )
        conn.execute("INSERT INTO eval_batch_runs VALUES (?, ?)", (baseline_batch_id, baseline_run_id))
        for i in range(1, 120):
            ev_id = f"ev-{i:03d}"
            conn.execute(
                "INSERT INTO eval_evidence VALUES (?, ?)",
                (ev_id, json.dumps({"evidence_id": ev_id, "dataset_id": "QA-D1", "probe": "retrieve"}, ensure_ascii=False)),
            )
        conn.commit()
    return {
        "qa_path": qa_path,
        "dataset_version": ds_version,
        "baseline_store": baseline_store,
        "baseline_batch_id": baseline_batch_id,
        "baseline_run_id": baseline_run_id,
    }


def _start_mock_8901(
    *,
    dataset_version: str,
    healthz_override: dict[str, Any] | None = None,
    new_batch_id: str = "aa11bb22cc33dd44ee55ff6677889900",
) -> tuple[ThreadingHTTPServer, str, dict[str, Any]]:
    state: dict[str, Any] = {
        "create_calls": 0,
        "poll_calls": 0,
        "metric_detail_queries": [],
        "idempotency_keys": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            if parsed.path == "/healthz":
                body = {
                    "status": "ok",
                    "provider": "openkb-eval-generic",
                    "target_id": "fastgpt_company_insurance",
                    "adapter_id": "fg_whitebox_company",
                    "track": "PUBLIC",
                    "dataset_version": dataset_version,
                    "fresh_measurement": True,
                }
                if healthz_override:
                    body.update(healthz_override)
                self._send(200, body)
                return
            if parsed.path.startswith("/api/v1/tasks/") and parsed.path.endswith("/detail"):
                state["poll_calls"] += 1
                task_id = parsed.path.split("/")[4]
                done = state["poll_calls"] >= 2
                self._send(
                    200,
                    {
                        "task": {
                            "id": task_id,
                            "adapter_id": "fg_whitebox_company",
                            "tested_system": "fastgpt_company_insurance",
                            "dataset_ids": ["QA-D1"],
                            "trigger_level": "T0",
                            "status": "completed" if done else "running",
                            "progress": 100 if done else 30,
                        },
                        "metrics": [
                            {
                                "metric_id": "recall_in_domain",
                                "metric_run_id": "recall_in_domain:QA-D1",
                                "dataset_ids": ["QA-D1"],
                            }
                        ],
                    },
                )
                return
            if parsed.path == "/api/v1/metrics/recall_in_domain/detail":
                qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                state["metric_detail_queries"].append(qs)
                required = {"tested_system", "adapter_id", "task_id", "metric_run_id", "dataset_ids"}
                if not required.issubset(qs):
                    self._send(400, {"error": {"code": "PROVIDER_TARGET_MISMATCH"}})
                    return
                self._send(
                    200,
                    {
                        "result": {
                            "metric_id": "recall_in_domain",
                            "name": "同域召回",
                            "task_id": qs["task_id"],
                            "adapter_id": "fg_whitebox_company",
                            "tested_system": "fastgpt_company_insurance",
                            "track": "PUBLIC",
                            "value": 0.34729879131139635,
                            "unit": "ratio",
                            "status": "observation",
                            "reason": "有效样本不足200，不出灯",
                            "confidence_interval": {
                                "level": 0.95,
                                "lower": 0.2832,
                                "upper": 0.4136,
                                "method": "percentile_bootstrap_95",
                            },
                            "sample": {"valid_count": 119, "total_count": 119, "excluded_count": 0},
                            "presentation": {
                                "minimum_samples_for_lights": 200,
                                "eligible_by_sample_size": False,
                                "policy_version": "result-policy-v2",
                            },
                            "qualification": {"reportable": True, "reason": None},
                            "provenance": {
                                "dataset_versions": {"QA-D1": dataset_version},
                                "probe_version": "1.0.0",
                                "scoring_version": "result-policy-v2",
                                "registry_version": "reg-v1",
                                "trigger_level": "T0",
                                "material_origin": "registered_resources",
                            },
                            "coverage": {
                                "selected_count": 119,
                                "successful_probe_count": 119,
                                "counted_count": 119,
                                "probe_coverage": 1.0,
                                "complete": True,
                            },
                            "target": {"operator": "at_least", "value": 0.9, "label": "同域 recall@5 目标线", "unit": "ratio"},
                            "record_kind": "formal",
                            "batch_id": new_batch_id,
                            "metric_run_id": "recall_in_domain:QA-D1",
                            "diagnostic_id": "echoed-from-8901",
                            "datasets": [
                                {
                                    "dataset_id": "QA-D1",
                                    "version": dataset_version,
                                    "sampling_strategy": "all",
                                    "selected_count": 119,
                                }
                            ],
                            "evidence_refs": [f"new-ev-{i:03d}" for i in range(1, 120)],
                        }
                    },
                )
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/api/v1/tasks/create":
                length = int(self.headers.get("Content-Length") or "0")
                _ = json.loads(self.rfile.read(length).decode("utf-8"))
                state["create_calls"] += 1
                state["idempotency_keys"].append(self.headers.get("Idempotency-Key"))
                self._send(
                    202,
                    {
                        "task_id": f"PROV-mock-{state['create_calls']:04d}",
                        "status": "running",
                        "progress": 5,
                    },
                )
                return
            self._send(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://{host}:{port}", state


def test_tailnet_proxy_routing_keeps_loopback_direct(monkeypatch):
    monkeypatch.setenv("OPENKB_EVAL_TAILSCALE_PROXY", "http://127.0.0.1:1056")
    assert is_loopback_host("http://127.0.0.1:8122/api/v1/health") is True
    assert is_loopback_host("http://localhost:8901/healthz") is True
    assert is_tailnet_host("http://100.91.92.68:8901/healthz") is True
    assert is_tailnet_host("http://127.0.0.1:8901/healthz") is False
    assert resolve_proxy_for_url("http://127.0.0.1:8901/healthz") is None
    assert resolve_proxy_for_url("http://100.91.92.68:8901/healthz") == "http://127.0.0.1:1056"
    assert resolve_proxy_for_url("http://192.168.1.5:8901/healthz") is None
    assert resolve_proxy_for_url("http://192.168.1.5:8901/healthz", proxy_url="http://127.0.0.1:1056") is None
    assert resolve_proxy_for_url("http://100.91.92.68:8901/healthz", proxy_url="http://127.0.0.1:1056") == "http://127.0.0.1:1056"


def test_request_meta_accepts_both_x_idempotency_key_and_idempotency_key():
    from openkb_eval.evolve.management.common import request_meta

    m1 = request_meta({"Idempotency-Key": "std-key-01"})
    assert m1.idempotency_key == "std-key-01"
    m2 = request_meta({"X-Idempotency-Key": "x-key-02", "Idempotency-Key": "std-key-01"})
    assert m2.idempotency_key == "x-key-02"


def test_http_provider_full_lifecycle_idempotency_and_shared_sync(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENKB_EVAL_MAIN_ROOT", raising=False)
    fx = _make_baseline_fixture(tmp_path)
    shared_db = tmp_path / "shared_v13_company.sqlite3"
    init_empty_v13_shared_db(shared_db)
    sync_report_store_with_corpus_fingerprint(
        fx["baseline_store"],
        shared_db,
        corpus_fingerprint="e4e06c870a061b1c",
        batch_ids=[fx["baseline_batch_id"]],
    )

    server, base_url, state = _start_mock_8901(dataset_version=fx["dataset_version"])
    try:
        provider = EvalProviderHttpMeasurementProvider(
            provider_base_url=base_url,
            baseline_store=fx["baseline_store"],
            baseline_task_id=fx["baseline_run_id"],
            baseline_batch_id=fx["baseline_batch_id"],
            baseline_system_version="unverified:fastgpt-company-effective-version-unavailable",
            current_version=lambda: "unverified:fastgpt-company-effective-version-unavailable",
            qa_path=fx["qa_path"],
            dataset_id="QA-D1",
            dataset_version=fx["dataset_version"],
            target_id="fastgpt_company_insurance",
            adapter_id="fg_whitebox_company",
            track="PUBLIC",
            metric_ids=("recall_in_domain",),
            retests_dir=tmp_path / "measurements",
            corpus_fingerprint="e4e06c870a061b1c",
            shared_db_path=shared_db,
            poll_start_s=0.05,
            poll_max_s=0.1,
        )
        mgmt_db = tmp_path / "formal_company.sqlite"
        mgmt = ManagementService(mgmt_db)
        svc = FreshMeasurementService(provider, mgmt, metric_ids=("recall_in_domain",))

        meta = RequestMeta(request_id="req-1", idempotency_key="company-live-key-01", user="qa1", role="operator")
        first = svc.start({"note": "serial observation test"}, meta)

        assert first["status"] == "completed"
        assert first["batch_id"] == "aa11bb22cc33dd44ee55ff6677889900"
        assert first["observation_only"] is True
        assert first["eligible_by_sample_size"] is False
        assert first["closeout_eligible"] is False
        assert first["measurement_scope_complete"] is False
        assert first["metrics"][0]["status"] == "observation"
        assert first["metrics"][0]["eligible_by_sample_size"] is False
        assert first["lamp_eligible"] is False
        assert first["gain_or_change_eligible"] is False
        assert first["system_version_bound"] is False
        assert first["eligibility"]["formal_gain"]["eligible"] is False
        assert first["shared_db_sync"]["ok"] is True
        assert first["idempotent_replay"] is False
        assert state["create_calls"] == 1
        assert len(state["metric_detail_queries"]) == 1
        assert state["metric_detail_queries"][0]["tested_system"] == "fastgpt_company_insurance"
        assert state["metric_detail_queries"][0]["adapter_id"] == "fg_whitebox_company"
        assert state["metric_detail_queries"][0]["dataset_ids"] == "QA-D1"

        run_json_path = Path(first["artifacts"]["runs_dir"]) / f"{first['run_id']}.json"
        run_artifact = json.loads(run_json_path.read_text(encoding="utf-8"))
        assert run_artifact["corpus"]["n_docs"] is None
        assert run_artifact["corpus"]["n_chunks"] is None
        assert run_artifact["corpus"]["n_collections"] is None

        # Replay with same request_key must NOT call 8901 again and still exposes per-request shared_db_sync
        second = svc.start({"note": "replay"}, meta)
        assert second["idempotent_replay"] is True
        assert second["replay"]["dispatched"] is False
        assert second["batch_id"] == first["batch_id"]
        assert second["shared_db_sync"]["ok"] is True
        assert state["create_calls"] == 1

        # Verify shared_db status_light is 'trend' per v1.3 DDL NOT NULL constraint
        with closing(sqlite3.connect(str(shared_db))) as conn:
            light = conn.execute(
                "SELECT rm.status_light FROM run_metric rm JOIN run r ON r.id = rm.run_id "
                "WHERE r.run_code = ? AND rm.metric_code = 'recall_in_domain'",
                ("aa11bb22cc33dd44ee55ff6677889900",),
            ).fetchone()
        assert light is not None and light[0] == "trend"

        # Shared DB automatically received the new batch with corpus fingerprint and passes comparability
        comp = check_shared_batch_comparability(
            shared_db,
            baseline_batch_id=fx["baseline_batch_id"],
            current_batch_id="aa11bb22cc33dd44ee55ff6677889900",
        )
        assert comp["ok"] is True
        assert comp["comparison_issue"] is None
        assert comp["current_fingerprints"]["QA-D1"]["corpus"] == "e4e06c870a061b1c"
        mgmt.close()
    finally:
        server.shutdown()
        server.server_close()


def test_http_provider_fails_closed_on_healthz_identity_mismatch(tmp_path):
    fx = _make_baseline_fixture(tmp_path)
    server, base_url, state = _start_mock_8901(
        dataset_version=fx["dataset_version"],
        healthz_override={"target_id": "fastgpt", "fresh_measurement": False},
    )
    try:
        provider = EvalProviderHttpMeasurementProvider(
            provider_base_url=base_url,
            baseline_store=fx["baseline_store"],
            baseline_task_id=fx["baseline_run_id"],
            baseline_batch_id=fx["baseline_batch_id"],
            baseline_system_version="unverified:fastgpt-company-effective-version-unavailable",
            current_version=lambda: "unverified:fastgpt-company-effective-version-unavailable",
            qa_path=fx["qa_path"],
            dataset_id="QA-D1",
            dataset_version=fx["dataset_version"],
            target_id="fastgpt_company_insurance",
            adapter_id="fg_whitebox_company",
            track="PUBLIC",
            metric_ids=("recall_in_domain",),
            retests_dir=tmp_path / "measurements",
            poll_start_s=0.05,
            poll_max_s=0.1,
        )
        mgmt = ManagementService(tmp_path / "formal.sqlite")
        svc = FreshMeasurementService(provider, mgmt, metric_ids=("recall_in_domain",))
        meta = RequestMeta(request_id="req-2", idempotency_key="bad-healthz-key", user="qa1", role="operator")
        with pytest.raises(ApiError) as exc_info:
            svc.start({}, meta)
        assert exc_info.value.code == 2042
        assert state["create_calls"] == 0
        mgmt.close()
    finally:
        server.shutdown()
        server.server_close()


def test_serial_provider_gate_prevents_concurrent_execution(tmp_path):
    fx = _make_baseline_fixture(tmp_path)
    provider = EvalProviderHttpMeasurementProvider(
        provider_base_url="http://127.0.0.1:18901",
        baseline_store=fx["baseline_store"],
        baseline_task_id=fx["baseline_run_id"],
        baseline_batch_id=fx["baseline_batch_id"],
        baseline_system_version="unverified:fastgpt-company-effective-version-unavailable",
        current_version=lambda: "unverified:fastgpt-company-effective-version-unavailable",
        qa_path=fx["qa_path"],
        dataset_id="QA-D1",
        dataset_version=fx["dataset_version"],
        target_id="fastgpt_company_insurance",
        adapter_id="fg_whitebox_company",
        track="PUBLIC",
        metric_ids=("recall_in_domain",),
        retests_dir=tmp_path / "serial_gate",
    )
    active = 0
    peak = 0
    counter_lock = threading.Lock()
    errors: list[BaseException] = []

    def _worker() -> None:
        nonlocal active, peak
        try:
            with provider._serial_provider_gate(timeout_s=5.0):
                with counter_lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.15)
                with counter_lock:
                    active -= 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert errors == []
    assert peak == 1


def test_target_metrics_never_rewrites_failed_or_na_to_observation(tmp_path):
    from types import SimpleNamespace

    from openkb_eval.agent_core.models import MetricResultStatus

    fx = _make_baseline_fixture(tmp_path)
    provider = EvalProviderHttpMeasurementProvider(
        provider_base_url="http://127.0.0.1:18901",
        baseline_store=fx["baseline_store"],
        baseline_task_id=fx["baseline_run_id"],
        baseline_batch_id=fx["baseline_batch_id"],
        baseline_system_version="unverified:fastgpt-company-effective-version-unavailable",
        current_version=lambda: "unverified:fastgpt-company-effective-version-unavailable",
        qa_path=fx["qa_path"],
        dataset_id="QA-D1",
        dataset_version=fx["dataset_version"],
        target_id="fastgpt_company_insurance",
        adapter_id="fg_whitebox_company",
        track="PUBLIC",
        metric_ids=("recall_in_domain",),
        retests_dir=tmp_path / "metrics_guard",
    )
    mgmt = ManagementService(tmp_path / "formal_guard.sqlite")
    try:
        svc = FreshMeasurementService(provider, mgmt, metric_ids=("recall_in_domain",))
        fake_batch = SimpleNamespace(
            metrics=[
                SimpleNamespace(
                    metric_id="recall_in_domain",
                    metric_version="v1",
                    unit="ratio",
                    status=MetricResultStatus.FAILED,
                    value=None,
                    sample_size=119,
                    dataset_id="QA-D1",
                    result_ref=None,
                    reason="upstream error",
                    source_status="failed",
                    eligible_by_sample_size=False,
                ),
                SimpleNamespace(
                    metric_id="acl_leak_rate",
                    metric_version="v1",
                    unit="ratio",
                    status=MetricResultStatus.N_A,
                    value=None,
                    sample_size=100,
                    dataset_id="SEC-D4",
                    result_ref=None,
                    reason="acl none",
                    source_status="na",
                    eligible_by_sample_size=False,
                ),
                SimpleNamespace(
                    metric_id="ndcg_at_10",
                    metric_version="v1",
                    unit="ratio",
                    status=MetricResultStatus.MEASURABLE,
                    value=0.44,
                    sample_size=119,
                    dataset_id="QA-D1",
                    result_ref="report-store://b/m",
                    reason=None,
                    source_status=None,
                    eligible_by_sample_size=None,
                ),
            ]
        )
        rows = svc._target_metrics(fake_batch)
        assert rows[0]["status"] == "FAILED"
        assert rows[0]["reportable"] is False
        assert rows[1]["status"] == "N_A"
        assert rows[1]["reportable"] is False
        assert rows[2]["status"] == "observation"
        assert rows[2]["eligible_by_sample_size"] is False
    finally:
        mgmt.close()
