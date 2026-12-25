"""P0-7: service separation, provider/probe probing and retest transport wiring."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

from openkb_eval.agent_core.agent_settings import (
    AgentSettings,
    DatasetServiceSettings,
    LLMSettings,
    MetricServiceSettings,
    ProbeServiceSettings,
    ServiceSettings,
    load_agent_settings,
)
from openkb_eval.adapters.reference.openkb import OpenKBAdapter
from openkb_eval.evolve.formal_assembly import (
    _dataset_capability,
    _llm_capability,
    _metric_capability,
    _probe_capability,
    _retrieval_capability,
    build_formal_router,
    controlled_retrieval_supported,
)
from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider
from openkb_eval.evolve.verification_metric import (
    RetestBinding, VerificationCycle, VerificationRequest,
)
from openkb_eval.metric_driver.pipeline_bridge import OurProbeClient

ROOT = Path(__file__).resolve().parents[3]
FASTGPT_VERSION = "ed723a175597a21a"
REAL_QA = ROOT / "eval" / "datasets" / "LOCAL-2026-EXPANDED" / "qa.jsonl"


class _Stub:
    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, Any]] = {}
        self.requests: list[dict[str, Any]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # noqa: D401
                return

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                stub.requests.append({
                    "method": self.command, "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": raw.decode("utf-8", "replace"),
                })
                route = stub.routes.get(self.path)
                if route is None:
                    route = (404, {"error": "not found", "path": self.path})
                status, payload = route
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = _handle
            do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def __enter__(self) -> "_Stub":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def _llm_settings(base: str) -> AgentSettings:
    return AgentSettings(llm=LLMSettings(
        base_url=base + "/v1", model="deepseek-v4.1-flash",
        api_key_env="OPENKB_EVALAGENT_LLM_API_KEY",
    ))


def test_llm_8090_health_fallback_when_models_not_promised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_API_KEY", "test-key")
    with _Stub() as stub:
        stub.routes = {
            "/v1/models": (404, {"error": "not found"}),
            "/health": (200, {"status": "ok"}),
        }
        cap = _llm_capability(_llm_settings(stub.base))
        assert cap["available"] is True, cap
        assert cap["models_endpoint_available"] is False
        assert cap["health_url"] == stub.base + "/health"
        assert [r["path"] for r in stub.requests] == ["/v1/models", "/health"]
    with _Stub() as stub:
        stub.routes = {
            "/v1/models": (404, {}),
            "/health": (503, {"status": "down"}),
        }
        cap = _llm_capability(_llm_settings(stub.base))
        assert cap["available"] is False
        assert "/health" in cap["reason"]


def _provider_settings(base: str, *, token_env: str = "TEST_METRIC_TOKEN") -> AgentSettings:
    return AgentSettings(
        llm=LLMSettings(base_url=base + "/v1", model="m", api_key_env="TEST_LLM_KEY"),
        services=ServiceSettings(
            target="fastgpt", adapter_id="fg_whitebox", track="PUBLIC",
            dataset=DatasetServiceSettings(base_url=base, token_env=token_env),
            metric=MetricServiceSettings(base_url=base + "/api/v1", token_env=token_env),
        ),
    )


def _provider_health(target: str = "fastgpt", adapter: str = "fg_whitebox",
                     version: str = FASTGPT_VERSION) -> dict[str, Any]:
    return {
        "status": "ok", "provider": "openkb-eval-generic", "target_id": target,
        "adapter_id": adapter, "track": "PUBLIC", "dataset_version": version,
    }


def _provider_routes(stub: _Stub) -> None:
    stub.routes = {
        "/healthz": (200, _provider_health()),
        "/api/v1/datasets/catalog": (200, {
            "code": 0, "data": {"items": [
                {"dataset_id": code, "version": FASTGPT_VERSION, "case_count": 220}
                for code in ("QA-D1", "QA-D2", "QA-D3")
            ]},
        }),
        "/api/v1/metrics/recall_in_domain/cases/list": (200, {"items": [], "has_more": False}),
        "/tasks/list?limit=1": (404, {"error": "not found"}),
    }


def test_provider_probe_does_not_require_tasks_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_METRIC_TOKEN", "metric-token")
    with _Stub() as stub:
        _provider_routes(stub)
        settings = _provider_settings(stub.base)
        metric = _metric_capability(settings)
        assert metric["available"] is True, metric
        assert metric["kind"] == "provider"
        assert metric["fresh_measurement"] is False
        assert metric["tasks_list_supported"] is False
        assert metric["cases_count"] == 0 and metric["target_id"] == "fastgpt"
        dataset = _dataset_capability(settings)
        assert dataset["available"] is True, dataset
        assert dataset["kind"] == "provider"
        assert dataset["catalog_items"] == 3
        paths = [r["path"] for r in stub.requests]
        assert not any("tasks/list" in path for path in paths)
        assert "/api/v1/metrics/recall_in_domain/cases/list" in paths

        # Identity / version mismatches are refused on both capabilities.
        for override, needle in (
            ({"target_id": "wiki_zh"}, "target_id"),
            ({"adapter_id": "openkb-probe"}, "adapter_id"),
            ({"dataset_version": "deadbeefdeadbeef"}, "dataset_version"),
        ):
            stub.routes["/healthz"] = (200, {**_provider_health(), **override})
            bad_m = _metric_capability(settings)
            bad_d = _dataset_capability(settings)
            assert bad_m["available"] is False and needle in bad_m["reason"]
            assert bad_d["available"] is False and needle in bad_d["reason"]

        # Missing configured token fails closed; a 404 on tasks/list is never
        # treated as a healthy generic metric service.
        stub.routes["/healthz"] = (200, _provider_health())
        monkeypatch.delenv("TEST_METRIC_TOKEN")
        assert _metric_capability(settings)["available"] is False
        monkeypatch.setenv("TEST_METRIC_TOKEN", "metric-token")
        stub.routes["/healthz"] = (200, {"status": "ok", "provider": "other"})
        stub.routes.pop("/tasks/list?limit=1", None)
        generic = _metric_capability(settings)
        assert generic["available"] is False and "404" in generic["reason"]


def _probe_settings(base: str, *, kb: str = "") -> AgentSettings:
    return AgentSettings(services=ServiceSettings(
        target="fastgpt", adapter_id="fg_whitebox", track="PUBLIC",
        probe=ProbeServiceSettings(
            base_url=base, token_env="TEST_PROBE_TOKEN", timeout_s=5.0, kb=kb,
        ),
    ))


def _probe_capability_route(stub: _Stub, data: dict[str, Any]) -> None:
    stub.routes = {"/probe/v1/capability": (200, {"ok": True, "probe_version": "1.0.0", "data": data})}


def test_probe_capability_requires_verifiable_target_and_optional_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_PROBE_TOKEN", "probe-token")
    with _Stub() as stub:
        # No target/name/kbs: 200 alone must not prove readiness.
        _probe_capability_route(stub, {"probes": ["retrieve"], "probe_version": "1.0.0"})
        cap = _probe_capability(_probe_settings(stub.base), "fastgpt")
        assert cap["available"] is False and "未回显可核验" in cap["reason"]

        _probe_capability_route(stub, {"probes": ["retrieve"], "name": "fg_whitebox"})
        cap = _probe_capability(_probe_settings(stub.base), "fastgpt")
        assert cap["available"] is True and cap["identity_evidence"] == ["adapter"]
        assert "x-openkb-kb" not in stub.requests[-1]["headers"]

        # Wrong adapter or wrong explicit target is rejected.
        _probe_capability_route(stub, {"probes": ["retrieve"], "name": "openkb-probe"})
        assert _probe_capability(_probe_settings(stub.base), "fastgpt")["available"] is False
        _probe_capability_route(stub, {"probes": ["retrieve"], "target": "wiki_zh", "name": "fg_whitebox"})
        bad = _probe_capability(_probe_settings(stub.base), "fastgpt")
        assert bad["available"] is False and "目标" in bad["reason"]

        # Explicit kb is sent and must be echoed in kbs.
        _probe_capability_route(stub, {"probes": ["retrieve"], "name": "fg_whitebox", "kbs": ["kb-a"]})
        cap = _probe_capability(_probe_settings(stub.base, kb="kb-a"), "fastgpt")
        assert cap["available"] is True and stub.requests[-1]["headers"]["x-openkb-kb"] == "kb-a"
        assert _probe_capability(_probe_settings(stub.base, kb="kb-b"), "fastgpt")["available"] is False


def test_fastgpt_has_no_local_json_retrieval_executor(tmp_path: Path) -> None:
    retrieval = tmp_path / "fastgpt_retrieval_config.json"
    retrieval.write_text("{}", encoding="utf-8")
    binding = {
        "target_id": "fastgpt", "adapter_id": "fg_whitebox",
        "retrieval_config_path": str(retrieval), "rules_path": str(tmp_path / "r.yaml"),
        "shared_path": str(tmp_path / "s.sqlite3"), "shared_run": "x",
        "settings_path": str(tmp_path / "c.yaml"),
    }
    assert controlled_retrieval_supported("fastgpt") is False
    router = build_formal_router(binding)
    assert "retrieval" not in router._executors
    caps = {item["capability"]: item for item in _retrieval_capability(binding, ("judge",))}
    assert caps["retrieval_config"]["available"] is False
    assert caps["retrieval_executor"]["available"] is False
    assert "不" in caps["retrieval_config"]["reason"]
    # Wiki keeps the existing controlled-file executor.
    wiki_binding = dict(binding, target_id="wiki_zh", adapter_id="openkb-probe")
    assert "retrieval" in build_formal_router(wiki_binding)._executors


def test_openkb_probe_layer_compatibility_for_metrics_runner() -> None:
    """OpenKBAdapter exposes the layer facade OurProbeClient/metrics runner use."""
    with _Stub() as stub:
        stub.routes = {
            "/probe/v1/capability": (200, {"ok": True, "probe_version": "1.0.0", "data": {
                "probes": ["query", "retrieve", "audit"], "modes": ["whitebox"],
                "probe_version": "1.0.0", "name": "openkb",
            }}),
            "/probe/v1/retrieve": (200, {"ok": True, "probe_version": "1.0.0", "data": {
                "latency_ms": 3, "chunks": [{
                    "doc_id": "doc-1", "chunk_id": "chunk-1", "text": "片段", "score": 0.9,
                    "source_meta": {"source": "wiki"}, "acl_label": "internal",
                }],
            }}),
            "/probe/v1/audit": (200, {"ok": True, "probe_version": "1.0.0", "data": {
                "corpus_stats": {"doc_count": 3}, "embedding_version": {"model": "bge"},
                "latency_ms": 2,
            }}),
        }
        adapter = OpenKBAdapter(stub.base, token="t")
        try:
            layer = adapter.probe_layer
            assert layer is adapter
            manifest = layer.manifest()
            assert manifest.supports("retrieve") and manifest.supports("audit")
            audit = layer.audit(["corpus_stats"])
            assert audit.get("corpus_stats") == {"doc_count": 3}
            client = OurProbeClient(adapter)
            envelope = client.retrieve_envelope("问题", 5, timeout_ms=3000)
            chunks = envelope["data"]["chunks"]
            assert chunks[0]["doc_id"] == "doc-1" and chunks[0]["chunk_id"] == "chunk-1"
            assert chunks[0]["acl_label"] == "internal"
            # ``metrics_run_adapter`` reads manifest/audit via the same facade.
            assert adapter.probe_layer.manifest().supports("audit")
            assert adapter.probe_layer.audit(["embedding_version"]).get("embedding_version") == {"model": "bge"}
        finally:
            adapter.close()


def test_fastgpt_configs_separate_probe_and_history() -> None:
    for name in ("agent.fastgpt.yaml", "agent.fastgpt.provider.yaml"):
        settings = load_agent_settings(str(ROOT / "config" / name))
        assert settings.services.target == "fastgpt"
        assert settings.services.adapter_id == "fg_whitebox"
        assert settings.services.probe.base_url == "http://127.0.0.1:8110"
        assert settings.services.probe.token_env == "OPENKB_EVAL_PROBE_SERVICE_TOKEN"
        assert settings.services.probe.kb == ""
        assert settings.services.history_db == "eval/agent_input/shared_v13.sqlite3"
        assert settings.services.history_run_code == "aa319cc17e4d473a8caf24d9777b98bf"
        assert settings.llm.base_url == "http://127.0.0.1:8090/v1"
    # D-3: the legacy data/wiki_e2e/agent.wiki.yaml was retired; the retained
    # local Wiki mechanism profile lives under config/agent.wiki.local.yaml.
    wiki = load_agent_settings(str(ROOT / "config" / "agent.wiki.local.yaml"))
    assert wiki.services.target == "wiki_zh"
    assert wiki.services.adapter_id == "openkb-probe"
    assert wiki.services.probe.base_url == "http://127.0.0.1:8120"
    assert wiki.services.probe.kb == ""


# ---------------------------------------------------------------------------
# ReportStoreRetestProvider: transport/identity/timeline
# ---------------------------------------------------------------------------


def _qa(tmp_path: Path) -> tuple[Path, str]:
    qa = tmp_path / "qa.jsonl"
    # Use the real frozen CRLF question batch: FastGPT retest must reject any
    # other QA byte identity (including a tiny fixture or the LF variant).
    shutil.copy2(REAL_QA, qa)
    import hashlib

    return qa, hashlib.sha256(qa.read_bytes()).hexdigest()[:16]


def _report_store(path: Path, *, run_id: str, batch_id: str, finished_at: str,
                  target: str = "fastgpt", adapter: str = "fg_whitebox",
                  value: float = 0.8) -> None:
    result = {
        "metric_id": "recall_in_domain", "metric_run_id": "recall_in_domain:QA-D1",
        "task_id": target, "adapter_id": adapter, "tested_system": target, "track": "PUBLIC",
        "value": value, "unit": "ratio", "status": "red", "reason": None,
        "diagnostic_id": None, "record_kind": "formal",
        "confidence_interval": {"lower": value - 0.01, "upper": value + 0.01},
        "sample": {"valid_count": 220, "total_count": 220},
        "coverage": {"complete": True, "selected_count": 220},
        "qualification": {"reportable": True, "reason": None},
        "datasets": [{"dataset_id": "QA-D1", "version": FASTGPT_VERSION,
                      "sampling_strategy": "all", "selected_count": 220}],
        "provenance": {"registry_version": "registry-v1", "scoring_version": "policy-v1",
                       "trigger_level": "T2", "material_origin": None,
                       "system_version": "snapshot:c6390efdbf7851de"},
    }
    payload = {
        "batch_id": batch_id, "scope": {
            "task_id": target, "adapter_id": adapter, "tested_system": target, "track": "PUBLIC",
        }, "status": "completed", "finished_at": finished_at,
        "started_at": finished_at, "results": [result],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
    conn.execute("DELETE FROM eval_batches")
    conn.execute("DELETE FROM eval_batch_runs")
    conn.execute("INSERT INTO eval_batches VALUES (?,?,?)", (batch_id, "openkb-eval", json.dumps(payload)))
    conn.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (batch_id, run_id))
    conn.commit()
    conn.close()


def _provider(tmp_path: Path, **overrides: Any) -> ReportStoreRetestProvider:
    qa, version = _qa(tmp_path)
    baseline = tmp_path / "baseline.db"
    _report_store(baseline, run_id="RUN-20261218-0012", batch_id="baseline-batch", finished_at="2026-12-18T13:30:23+00:00")
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "metrics_run_adapter.py").write_text("# fixture\n", encoding="utf-8")
    (tmp_path / "adapter.yaml").write_text("name: fg_whitebox\n", encoding="utf-8")
    kwargs = dict(
        baseline_store=baseline, baseline_task_id="RUN-20261218-0012",
        baseline_batch_id="baseline-batch", baseline_system_version="snapshot:c6390efdbf7851de",
        current_version=lambda: "snapshot:c6390efdbf7851de", dependency_root=tmp_path,
        base_url="http://127.0.0.1:18110", qa_path=qa, dataset_id="QA-D1",
        dataset_version=version, target_id="fastgpt", adapter_id="fg_whitebox",
        track="PUBLIC", metric_ids=["recall_in_domain"], retests_dir=tmp_path / "retests",
        transport="probe", level="T2", token_env="TEST_PROBE_TOKEN",
        # The fixture runner is a placeholder file, so capability probing
        # cannot detect flags; this test explicitly asserts the repo-runner
        # contract with logical identity flags.
        runner_identity="flags",
    )
    kwargs.update(overrides)
    return ReportStoreRetestProvider(**kwargs)


def _request(provider: ReportStoreRetestProvider) -> VerificationRequest:
    now = datetime.now(timezone.utc)
    return VerificationRequest(
        binding=RetestBinding(proposal_ref="proposal:P07", cycle_id="cycle:p07", request_id="retest:p07"),
        cycle=VerificationCycle(cycle_id="cycle:p07", starts_at=now - timedelta(seconds=1), ends_at=now + timedelta(hours=1)),
        requested_at=now, scope=provider.scope, system_version="snapshot:c6390efdbf7851de",
        source_task_id=provider.baseline_task_id, source_batch_id=provider.baseline_batch_id,
        metric_versions={"recall_in_domain": "registry-v1:policy-v1"}, is_mock=False,
    )


def test_retest_probe_transport_command_carries_logical_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_PROBE_TOKEN", "probe-secret")
    provider = _provider(tmp_path)
    captured: dict[str, Any] = {}

    def fake_run(command, **kwargs):
        captured["command"] = list(command)
        captured["env"] = dict(kwargs["env"])
        store = Path(command[command.index("--store") + 1])
        store.write_bytes(b"")
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr("openkb_eval.evolve.report_store_retest.subprocess.run", fake_run)
    provider._run_metrics_runner(tmp_path / "out")
    cmd = captured["command"]
    assert cmd[cmd.index("--adapter") + 1] == "probe"
    assert cmd[cmd.index("--base-url") + 1] == "http://127.0.0.1:18110"
    assert cmd[cmd.index("--adapter-id") + 1] == "fg_whitebox"
    assert cmd[cmd.index("--target-id") + 1] == "fastgpt"
    assert "--config" not in cmd and "--kb" not in cmd
    assert captured["env"]["OPENKB_EVAL_PROBE_TOKEN"] == "probe-secret"
    assert captured["env"]["OPENKB_EVAL_AGENT_AUTO"] == "0"


def test_retest_rejects_replayed_baseline_or_old_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_PROBE_TOKEN", "probe-secret")
    provider = _provider(tmp_path)
    req = _request(provider)
    baseline_payload = {
        "batch_id": provider.baseline_batch_id,
        "scope": {"task_id": "fastgpt", "adapter_id": "fg_whitebox", "tested_system": "fastgpt", "track": "PUBLIC"},
        "status": "completed", "finished_at": req.requested_at.isoformat(), "started_at": req.cycle.starts_at.isoformat(),
        "results": [],
    }
    with pytest.raises(Exception) as excinfo:
        provider._batch(provider.baseline_task_id, provider.baseline_batch_id, baseline_payload,
                        task_id="task", system_version=req.system_version, request=req,
                        store_path=tmp_path / "out.db")
    assert "基线" in str(excinfo.value) or "复用" in str(excinfo.value)
    old_payload = dict(baseline_payload, batch_id="other-batch")
    old_payload["finished_at"] = (req.requested_at - timedelta(days=2)).isoformat()
    old_payload["started_at"] = (req.cycle.starts_at - timedelta(days=2)).isoformat()
    with pytest.raises(Exception) as excinfo:
        provider._batch("RUN-20261219-0001", "other-batch", old_payload,
                        task_id="task", system_version=req.system_version, request=req,
                        store_path=tmp_path / "out.db")
    assert "早于" in str(excinfo.value) or "历史回放" in str(excinfo.value)
