"""Default demo runs live HTTP Probe/Dataset/Metric without silently falling back to mock."""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import yaml

from openkb_eval.agent_core.agent_settings import (
    AgentSettings,
    BudgetSettings,
    DatasetServiceSettings,
    LLMSettings,
    MetricServiceSettings,
    PerceptionSettings,
    ProbeServiceSettings,
    ServiceSettings,
)
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import PerceptionOutcome, TriggerLevel, TriggerType
from openkb_eval.evolve.demo import main, run_demo
from openkb_eval.evolve.llm.base import LLMRequest, LLMResponse
from openkb_eval.evolve.rules import MetricSample
from openkb_eval.evolve.stages.perception import PerceptionInput


_TARGET = "SYS-LIVE"
_ADAPTER = "qa-adapter"
_DATASET = "QA-D2"
_DATASET_VERSION = "fixture-v1"
_SAMPLING = {"strategy": "first", "count": 10, "seed": 5}


def _write_rules(tmp_path: Any) -> str:
    path = tmp_path / "rules.yaml"
    path.write_text(
        """
rules_version: live-test
is_example: false
rules:
  - rule_id: LIVE-001
    rule_version: '1'
    applies_to: {metric_ids: [recall_cross_domain]}
    window: {periods: 2}
    threshold: {type: down_by_pp, value: 5}
    preconditions: {min_sample_size: 50, same_dataset_version: true}
    action: create_incident
    enabled: true
""",
        encoding="utf-8",
    )
    return str(path)


def _write_registry(tmp_path: Any) -> str:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({
        "version": "live-test",
        "metrics": [
            {"metric_id": "recall_cross_domain", "trigger_levels": ["T2", "T3"],
             "backend_type": "deterministic"}
        ],
    }), encoding="utf-8")
    return str(path)


def _settings(tmp_path: Any) -> AgentSettings:
    return AgentSettings(
        llm=LLMSettings(
            base_url="https://model.local/v1", model="fake-model",
            api_key_env="OPENKB_EVALAGENT_LLM_API_KEY",
        ),
        budget=BudgetSettings(),
        perception=PerceptionSettings(rules_path=_write_rules(tmp_path)),
        services=ServiceSettings(
            target=_TARGET,
            adapter_id=_ADAPTER,
            workspace_id="ws-live",
            track="PRIVATE",
            probe=ProbeServiceSettings(
                base_url="https://probe.local",
                token_env="OPENKB_EVALAGENT_PROBE_TOKEN",
                timeout_s=5,
            ),
            dataset=DatasetServiceSettings(
                base_url="https://dataset.local", token_env="", timeout_s=5,
            ),
            metric=MetricServiceSettings(
                base_url="https://metric.local/api/v1",
                token_env="OPENKB_EVALAGENT_METRIC_TOKEN",
                timeout_s=5,
                poll_start_s=0.01,
                poll_max_s=0.01,
                total_timeout_s=5,
                judge_timeout_s=5,
                max_retries=0,
                registry_path=_write_registry(tmp_path),
            ),
            sampling=dict(_SAMPLING),
            probe_evidence_dir=str(tmp_path / "evidence"),
        ),
    )


def _perception() -> PerceptionInput:
    sample = MetricSample(
        metric_id="recall_cross_domain",
        dataset_version=f"{_DATASET}@{_DATASET_VERSION}",
        periods=("2026-W40", "2026-W41"),
        values=(0.86, 0.77),
        sample_sizes=(100, 100),
        result_statuses=("MEASURABLE", "MEASURABLE"),
        is_mock=False,
    )
    return PerceptionInput(
        target_id=_TARGET,
        metric_samples=(sample,),
        trigger_type=TriggerType.METRIC_DROP,
        is_mock=False,
    )


class _FakeLLM:
    model_name = "fake-live"

    def __init__(self, enabled: bool = True) -> None:
        self.requests: list[LLMRequest] = []
        self._enabled = enabled

    def __enter__(self) -> _FakeLLM:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def complete(self, request: LLMRequest, budget: Any) -> LLMResponse:
        budget.consume_llm_call()
        self.requests.append(request)
        if request.task == "plan_recipe":
            raw = {
                "recipe_id": "RCP-LIVE-1",
                "incident_ref": "INC-RUN-LIVE-1",
                "intent": "确认真实跨域召回下降",
                "steps": [
                    {
                        "step_id": 1, "tool": "probe.audit",
                        "params": {"scopes": ["changelog"]},
                        "purpose": "查看变更记录", "expected_evidence": "变更记录",
                        "stop_condition": "取得变更记录或不可用",
                    },
                    {
                        "step_id": 2, "tool": "metric.run",
                        "params": {"metric_id": "recall_cross_domain",
                                   "dataset_version": _DATASET_VERSION},
                        "purpose": "复核指标", "expected_evidence": "召回指标点估计",
                        "stop_condition": "取得指标结果或 N/A",
                    },
                    {
                        "step_id": 3, "tool": "probe.retrieve",
                        "params": {"query": "跨域召回", "k": 3},
                        "purpose": "查看检索片段", "expected_evidence": "检索召回片段",
                        "stop_condition": "取得检索结果或不可用",
                    },
                ],
                "dataset_refs": [
                    {"dataset_id": _DATASET, "dataset_version": _DATASET_VERSION}
                ],
                "sampling_intent": {
                    "sample_size": 10, "stratification": [], "rationale": "按目录采样",
                },
                "execution_policy_ref": "policy://live/default",
                "rationale": "真实工具取证",
            }
        else:
            raw = {
                "attribution": {
                    "attribution_id": "ATTR-RUN-LIVE-1",
                    "incident_ref": "INC-RUN-LIVE-1",
                    "status": "SUFFICIENT_EVIDENCE",
                    "root_cause_class": "RETRIEVAL",
                    "hypothesis": "检索召回结果异常导致指标下降",
                    "evidence_chain": [
                        {
                            "evidence_id": "EV-02",
                            "source": "METRIC_RESULT",
                            "locator": "metrics/recall_cross_domain/detail?x=1",
                            "supports": "召回指标点估计",
                        }
                    ],
                    "contradicting_evidence": [],
                    "missing_evidence": [],
                    "confidence_note": "",
                    "needs_further_probe": False,
                    "proposed_checks": [],
                    "source_run_ids": [],
                },
                "change_proposals": [],
            }
        return LLMResponse(raw=raw, model=self.model_name)


def _probe_handler(request: httpx.Request) -> httpx.Response:
    assert request.headers["Authorization"] == "Bearer probe-token"
    if request.url.path == "/probe/v1/capability":
        return httpx.Response(200, json={
            "ok": True, "probe_version": "1.0.0",
            "data": {
                "probes": ["audit", "retrieve", "query"],
                "modes": ["blackbox"],
                "probe_version": "1.0.0",
                "default_kb": _TARGET,
                "audit_scopes_detail": {"changelog": ["change_id", "summary"]},
            },
        })
    if request.url.path == "/probe/v1/audit":
        return httpx.Response(200, json={
            "ok": True, "probe_version": "1.0.0",
            "data": {
                "changelog": [{"change_id": "CHG-1", "summary": "索引重建"}],
                "corpus_stats": {"doc_count": 10},
                "embedding_version": {"current_fingerprint": "emb-1"},
                "latency_ms": 5,
                "kb": _TARGET,
            },
        })
    if request.url.path == "/probe/v1/retrieve":
        return httpx.Response(200, json={
            "ok": True, "probe_version": "1.0.0",
            "data": {
                "latency_ms": 5,
                "kb": _TARGET,
                "chunks": [
                    {
                        "doc_id": "doc-1", "text": "跨域召回片段", "score": 0.9,
                        "source_meta": {"source": "wiki"}, "acl_label": "internal",
                    }
                ],
            },
        })
    raise AssertionError(f"unexpected probe path {request.url.path}")


def _dataset_handler(request: httpx.Request) -> httpx.Response:
    assert request.headers["X-Workspace-Id"] == "ws-live"
    return httpx.Response(200, json={
        "code": 0, "request_id": "req-live",
        "data": {
            "items": [{
                "dataset_id": _DATASET,
                "version": _DATASET_VERSION,
                "name": "QA D2",
                "track": "PRIVATE",
                "group": "retrieval_qa",
                "version_locked": False,
                "case_schema_ref": "schema://qa",
                "case_schema_provisioned": True,
                "case_schema_fields": ["case_id"],
                "sampling_constraints": {
                    "max_sample_size": 100,
                    "strategies": ["first", "random", "all"],
                    "require_role": "operator",
                },
                "access_boundary": {
                    "gold_visible_to": ["metric"],
                    "raw_sample_channel": "execution-chain-only",
                },
                "case_count": 10,
            }]
        },
    })


class _MetricApi:
    def __init__(self) -> None:
        self.diagnostic_id = ""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer metric-token"
        if request.url.path == "/api/v1/tasks/create":
            body = json.loads(request.content)
            self.diagnostic_id = body["diagnostic_id"]
            return httpx.Response(202, json={
                "task_id": "TASK-LIVE-1",
                "status": "queued",
                "progress": 0,
                "report_ids": [],
                "report_status": "not_generated",
            })
        if request.url.path == "/api/v1/tasks/TASK-LIVE-1/detail":
            return httpx.Response(200, json={
                "task": {
                    "id": "TASK-LIVE-1",
                    "adapter_id": _ADAPTER,
                    "tested_system": _TARGET,
                    "dataset_ids": [_DATASET],
                    "status": "completed",
                    "trigger_level": "T2",
                },
                "metrics": [{
                    "metric_id": "recall_cross_domain",
                    "metric_run_id": f"recall_cross_domain:{_DATASET}",
                    "dataset_ids": [_DATASET],
                }],
            })
        if request.url.path == "/api/v1/metrics/recall_cross_domain/detail":
            assert request.url.params["task_id"] == "TASK-LIVE-1"
            assert request.url.params["dataset_id"] == _DATASET
            return httpx.Response(200, json={"result": {
                "metric_id": "recall_cross_domain",
                "metric_run_id": f"recall_cross_domain:{_DATASET}",
                "task_id": "TASK-LIVE-1",
                "batch_id": "BATCH-LIVE-1",
                "diagnostic_id": self.diagnostic_id,
                "adapter_id": _ADAPTER,
                "tested_system": _TARGET,
                "track": "PRIVATE",
                "status": "observation",
                "reason": "live test",
                "value": 0.7,
                "unit": "ratio",
                "sample": {
                    "valid_count": 10, "total_count": 10,
                    "excluded_count": 0, "scanned_count": 10,
                },
                "confidence_interval": {
                    "level": 0.95, "lower": 0.5, "upper": 0.8,
                    "method": "bootstrap",
                },
                "qualification": {"reportable": False, "reason": "diagnostic"},
                "coverage": {
                    "selected_count": 10, "successful_probe_count": 10,
                    "counted_count": 10, "complete": True,
                },
                "record_kind": "diagnostic",
                "provenance": {"trigger_level": "T2"},
                "diagnostics": {},
                "datasets": [{
                    "dataset_id": _DATASET,
                    "version": _DATASET_VERSION,
                    "sampling_strategy": "first:count=10:seed=5",
                    "selected_count": 10,
                }],
                "evidence_refs": ["ref-1"],
                "scoring_evidence_refs": ["ref-2"],
            }})
        raise AssertionError(f"unexpected metric path {request.url.path}")


def test_default_run_demo_uses_live_tools_and_live_llm(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openkb_eval.evolve import demo, live_services

    settings = _settings(tmp_path)
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "probe-token")
    monkeypatch.setenv("OPENKB_EVALAGENT_METRIC_TOKEN", "metric-token")
    monkeypatch.setattr(demo, "load_env_file", lambda *_: False)

    fake_llm = _FakeLLM()
    from openkb_eval.agent_core.config import EvalAgentLLMConfig
    monkeypatch.setattr(
        demo, "build_llm_config",
        lambda _: EvalAgentLLMConfig(
            base_url="https://model.local/v1", api_key="k", model="fake-model",
        ),
    )
    import openkb_eval.evolve.llm.openai_compat as compat
    monkeypatch.setattr(compat, "OpenAICompatClient", lambda _: fake_llm)

    original_build = live_services.build_live_tools
    metric_api = _MetricApi()

    def _build(settings_arg: AgentSettings, **kwargs: Any) -> Any:
        return original_build(
            settings_arg,
            **kwargs,
            probe_transport=httpx.MockTransport(_probe_handler),
            dataset_http_transport=httpx.MockTransport(_dataset_handler),
            metric_transport=httpx.MockTransport(metric_api),
        )

    monkeypatch.setattr(live_services, "build_live_tools", _build)
    result = run_demo(
        run_id="RUN-LIVE-1",
        settings=settings,
        trigger_level=TriggerLevel.T2,
        replay_input=_perception(),
        incident_db=tmp_path / "incidents.sqlite",
    )
    assert result.log.terminal_state.value == "COMPLETED"
    assert result.log.sources is not None
    assert result.log.sources.llm == "online"
    assert result.log.sources.probe == "live"
    assert result.log.sources.metric == "live"
    assert result.log.sources.dataset == "live"
    assert result.log.sources.persistence == "local_sqlite"
    assert result.log.mock_boundary.probe is False
    assert result.log.mock_boundary.metric is False
    assert result.log.mock_boundary.dataset is False
    assert result.log.perception is not None
    assert result.log.perception.outcome is PerceptionOutcome.INCIDENT
    assert result.context.recipe is not None
    steps = {step.tool: step for step in result.context.action_report.steps}
    assert steps["probe.audit"].status.value == "OK"
    assert steps["metric.run"].status.value == "OK"
    assert steps["probe.retrieve"].status.value == "OK"
    assert all(not step.is_mock for step in result.context.action_report.steps)
    assert all(not item.is_mock for item in result.context.action_report.evidence)
    assert any(item.locator.startswith("file://") for item in result.context.action_report.evidence)
    assert any("metrics/recall_cross_domain/detail" in item.locator
               for item in result.context.action_report.evidence)
    assert len(fake_llm.requests) == 2
    assert result.log.total_cost.probe_calls == 2
    assert (tmp_path / "evidence").is_dir()
    from openkb_eval.agent_core.persistence import DuplicateRunLogError, SqliteRunLogStore

    with SqliteRunLogStore(tmp_path / "incidents.sqlite") as logs:
        assert logs.get("RUN-LIVE-1") == result.log
    with pytest.raises(DuplicateRunLogError):
        run_demo(run_id="RUN-LIVE-1", settings=settings, replay_input=_perception(),
                 incident_db=tmp_path / "incidents.sqlite")
    assert len(fake_llm.requests) == 2

    import sqlite3
    from contextlib import closing

    shared = tmp_path / "shared.sqlite"
    with closing(sqlite3.connect(shared)) as db:
        db.execute("CREATE TABLE evaluation_run (run_code TEXT PRIMARY KEY)")
    before = shared.read_bytes()
    with pytest.raises(ConfigError) as exc:
        run_demo(run_id="RUN-LIVE-2", settings=settings, replay_input=_perception(),
                 incident_db=shared)
    assert exc.value.error_code == "SHARED_WRITE_UNSUPPORTED"
    assert shared.read_bytes() == before


def test_default_demo_fails_loudly_without_service_config(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openkb_eval.evolve import demo

    monkeypatch.setattr(demo, "load_env_file", lambda *_: False)
    with pytest.raises(ConfigError) as exc:
        run_demo(run_id="RUN-LIVE-MISSING", settings=AgentSettings())
    assert exc.value.error_code == "LIVE_SERVICE_CONFIG_MISSING"


def test_cli_default_returns_config_error_without_services(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from openkb_eval.evolve import demo

    monkeypatch.setattr(demo, "load_env_file", lambda *_: False)
    config = tmp_path / "agent.yaml"
    config.write_text(
        yaml.safe_dump({
            "perception": {"rules_path": _write_rules(tmp_path)},
        }),
        encoding="utf-8",
    )
    code = main(["--config", str(config), "--run-id", "RUN-LIVE-CLI"])
    err = capsys.readouterr().err
    assert code == 2 and "LIVE_SERVICE_CONFIG_MISSING" not in err
    assert "真实联调缺少配置" in err


def test_live_mode_does_not_register_inject_or_rollback(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openkb_eval.evolve import live_services

    settings = _settings(tmp_path)
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "probe-token")
    monkeypatch.setenv("OPENKB_EVALAGENT_METRIC_TOKEN", "metric-token")
    original_build = live_services.build_live_tools
    metric_api = _MetricApi()

    def _build(settings_arg: AgentSettings, **kwargs: Any) -> Any:
        return original_build(
            settings_arg, **kwargs,
            probe_transport=httpx.MockTransport(_probe_handler),
            dataset_http_transport=httpx.MockTransport(_dataset_handler),
            metric_transport=httpx.MockTransport(metric_api),
        )

    monkeypatch.setattr(live_services, "build_live_tools", _build)
    with live_services.build_live_tools(settings, run_id="RUN-LIVE-TOOLS") as tools:
        names = {spec.name for spec in tools.registry.list_specs()}
        assert names == {
            "probe.capability", "probe.query", "probe.retrieve", "probe.audit",
            "dataset.list", "metric.run",
        }
        assert "probe.inject" not in names and "probe.rollback" not in names
