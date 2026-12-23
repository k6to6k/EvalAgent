"""真实联调装配：Probe / Dataset / Metric 的统一入口与本地证据落盘。

边界：
- 本模块只解析配置、构造 HTTP 客户端和工具注册表，不把密钥写入日志或返回值；
- 真实联调要求显式配置目标系统、适配器、题库空间和三服务地址；缺配置直接报错，
  不允许静默退回 Mock；
- ``probe.inject`` / ``probe.rollback`` 是写操作：随 capability 声明注册进 registry，但执行
  受 ``action.inject_enabled`` + 成对授权 + 注入专用令牌三重门禁，默认关闭。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from openkb_eval.agent_core.agent_settings import AgentSettings, DEFAULT_PROJECT_ROOT
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import TriggerLevel
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.catalog import MetricCatalog
from openkb_eval.evolve.dataset_catalog import DatasetCatalogSnapshot
from openkb_eval.evolve.t0_solver import StaticMetricRegistry, load_registry_from_json
from openkb_eval.evolve.tools.dataset_catalog import DatasetCatalogTool
from openkb_eval.evolve.tools.dataset_catalog_http import HttpxDatasetCatalogTransport
from openkb_eval.evolve.tools.handoff_metric import MetricTaskPolicy
from openkb_eval.evolve.tools.http_tools import build_http_tools
from openkb_eval.evolve.tools.metric_http import (
    HttpDiagnosticMetricRunTool,
    create_metric_http_client,
)
from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport
from openkb_eval.evolve.tools.probe_protocol import ReadOnlyProbeObservation


@dataclass(frozen=True)
class LiveTooling:
    """一次真实联调的工具注册表和目录快照；HTTP 客户端由 ``close`` 统一关闭。"""

    registry: ToolRegistry
    catalog: DatasetCatalogSnapshot
    probe_version: str
    metric: HttpDiagnosticMetricRunTool
    dataset: DatasetCatalogTool
    probe: HttpxReadOnlyProbeTransport
    metric_client: Any
    dataset_transport: HttpxDatasetCatalogTransport

    def close(self) -> None:
        self.metric_client.close()
        self.dataset_transport.close()
        self.probe.close()

    def __enter__(self) -> LiveTooling:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _require_http_url(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} 未配置", error_code="LIVE_SERVICE_CONFIG_MISSING")
    try:
        url = urlsplit(value.strip())
        hostname = url.hostname
    except ValueError:
        raise ConfigError(f"{name} 不是有效 URL", error_code="LIVE_SERVICE_CONFIG_INVALID") from None
    if (url.scheme not in ("http", "https") or not hostname
            or url.username is not None or url.password is not None
            or url.query or url.fragment):
        raise ConfigError(
            f"{name} 必须是无凭据、查询与片段的 HTTP(S) 地址",
            error_code="LIVE_SERVICE_CONFIG_INVALID",
        )
    return value.strip()


def _resolve_secret(env_name: str, *, required: bool) -> str | None:
    if not env_name:
        if required:
            raise ConfigError("服务令牌环境变量名未配置", error_code="LIVE_SERVICE_CONFIG_MISSING")
        return None
    value = os.environ.get(env_name, "").strip()
    if not value:
        if required:
            raise ConfigError(
                f"缺少服务令牌环境变量 {env_name}（只写变量名，不要写进配置文件）",
                error_code="LIVE_SERVICE_TOKEN_MISSING",
            )
        return None
    return value


_PROBE_TOKEN_ENV_FALLBACKS = (
    "OPENKB_EVAL_PROBE_SERVICE_TOKEN",
    "OPENKB_EVAL_PROBE_TOKEN",
    "OPENKB_EVALAGENT_PROBE_TOKEN",
)


def _effective_probe_base_url(services: Any) -> str:
    """Explicit services.probe.base_url wins; env is a compatibility fallback.

    Wiki local stacks bind an explicit 8120 URL while the FastGPT provider can
    be wired through the unified 8110 probe service.  A process-wide
    OPENKB_EVAL_PROBE_SERVICE_URL must not silently redirect an explicitly
    configured Wiki endpoint; it is used only when the YAML leaves base_url
    empty.
    """
    explicit = str(getattr(services.probe, "base_url", "") or "").strip()
    if explicit:
        return explicit
    return os.environ.get("OPENKB_EVAL_PROBE_SERVICE_URL", "").strip()


def _effective_probe_token(services: Any, *, required: bool = True) -> str | None:
    """Configured token_env first, then the legacy/new probe env aliases.

    Subprocess boundaries (report_store_retest) historically export
    OPENKB_EVAL_PROBE_TOKEN; the unified service/client uses
    OPENKB_EVAL_PROBE_SERVICE_TOKEN.  The explicit token_env remains
    authoritative when it has a value; aliases only fill an unset slot.
    """
    configured = str(getattr(services.probe, "token_env", "") or "").strip()
    if configured:
        value = os.environ.get(configured, "").strip()
        if value:
            return value
    for name in _PROBE_TOKEN_ENV_FALLBACKS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    if required:
        names = ([configured] if configured else []) + list(_PROBE_TOKEN_ENV_FALLBACKS)
        raise ConfigError(
            "缺少服务令牌环境变量 " + " / ".join(names)
            + "（只写变量名，不要写进配置文件）",
            error_code="LIVE_SERVICE_TOKEN_MISSING",
        )
    return None


def _resolve_registry_path(path_value: str) -> Path:
    if not path_value:
        raise ConfigError(
            "services.metric.registry_path 未配置，无法校验真实 Metric 契约",
            error_code="LIVE_SERVICE_CONFIG_MISSING",
        )
    path = Path(path_value)
    if not path.is_absolute():
        # 与 t0_solver 同一口径：配置里的相对路径按工程根解析。
        path = DEFAULT_PROJECT_ROOT / path
    if not path.is_file():
        raise ConfigError(
            f"指标注册表不存在: {path}", error_code="METRIC_REGISTRY_UNREADABLE"
        )
    return path


def validate_services(settings: AgentSettings, *, trigger_level: TriggerLevel) -> None:
    """启动前把真实联调必需的字段/环境变量一次列清，避免跑到中途才失败。"""
    services = settings.services
    missing: list[str] = []
    if not services.target.strip():
        missing.append("services.target")
    if not services.adapter_id.strip():
        missing.append("services.adapter_id")
    if not services.workspace_id.strip():
        missing.append("services.workspace_id")
    if not _effective_probe_base_url(services):
        missing.append("services.probe.base_url")
    if not services.dataset.base_url.strip():
        missing.append("services.dataset.base_url")
    if not services.metric.base_url.strip():
        missing.append("services.metric.base_url")
    if not services.metric.registry_path.strip():
        missing.append("services.metric.registry_path")
    if not services.sampling:
        missing.append("services.sampling")
    if trigger_level not in (TriggerLevel.T2, TriggerLevel.T3):
        raise ConfigError(
            "真实联调的 Action 需要 T2 或 T3 触发级别",
            error_code="LIVE_SERVICE_LEVEL_UNSUPPORTED",
        )
    if missing:
        raise ConfigError(
            "真实联调缺少配置: " + ", ".join(missing) + "；请在 config/agent.yaml 的 services 段补齐",
            error_code="LIVE_SERVICE_CONFIG_MISSING",
        )
    _require_http_url(_effective_probe_base_url(services), "services.probe.base_url")
    _require_http_url(services.dataset.base_url, "services.dataset.base_url")
    _require_http_url(services.metric.base_url, "services.metric.base_url")
    _effective_probe_token(services, required=True)
    _resolve_secret(services.dataset.token_env, required=False)
    _resolve_secret(services.metric.token_env, required=True)


class _EvidenceWriter:
    """把 Probe 原始包络写入受控证据目录，只返回 file:// 引用，不把正文塞进日志。"""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def __call__(self, observation: ReadOnlyProbeObservation) -> str:
        payload = observation.raw_envelope()
        body = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        digest = hashlib.sha256(body).hexdigest()
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{digest}.json"
        if not path.exists():
            path.write_bytes(body)
        return path.resolve().as_uri()


def _registry_catalog(path: Path) -> MetricCatalog:
    """从注册表快照构造 MetricCatalog 协议实现（接口与 t0_solver 的 StaticMetricRegistry 一致）。"""
    return StaticMetricRegistry(load_registry_from_json(path))


def build_live_tools(
    settings: AgentSettings,
    *,
    run_id: str,
    level: TriggerLevel = TriggerLevel.T2,
    probe_transport: Any = None,
    dataset_http_transport: Any = None,
    metric_transport: Any = None,
) -> LiveTooling:
    """按 services 配置装配真实 HTTP 工具，并把 Probe/Dataset/Metric 放入同一个 registry。"""
    services = settings.services
    probe_token = _effective_probe_token(services, required=True)
    metric_token = _resolve_secret(services.metric.token_env, required=True)
    dataset_token = _resolve_secret(services.dataset.token_env, required=False)
    assert probe_token is not None and metric_token is not None
    evidence_dir = Path(services.probe_evidence_dir or f"results/evidence/{run_id}")
    if not evidence_dir.is_absolute():
        evidence_dir = DEFAULT_PROJECT_ROOT / evidence_dir

    metric_client = create_metric_http_client(
        _require_http_url(services.metric.base_url, "services.metric.base_url"),
        bearer_token=metric_token,
        timeout_s=services.metric.timeout_s,
        transport=metric_transport,
    )
    dataset_transport: HttpxDatasetCatalogTransport | None = None
    probe: HttpxReadOnlyProbeTransport | None = None
    try:
        dataset_transport = HttpxDatasetCatalogTransport(
            _require_http_url(services.dataset.base_url, "services.dataset.base_url"),
            workspace_id=services.workspace_id,
            default_headers=(
                {"Authorization": f"Bearer {dataset_token}"} if dataset_token else {}
            ),
            transport=dataset_http_transport,
        )
        probe = HttpxReadOnlyProbeTransport(
            _require_http_url(_effective_probe_base_url(services), "services.probe.base_url"),
            probe_token,
            # kb is an optional knowledge-base route, not the target identity.
            # FastGPT (fg_whitebox) uses its default dataset and needs no kb.
            kb=(services.probe.kb or None),
            is_mock=False,
            transport=probe_transport,
            query_timeout_ms=int(services.probe.timeout_s * 1000),
            retrieve_timeout_ms=int(services.probe.timeout_s * 1000),
            audit_timeout_ms=int(services.probe.timeout_s * 1000),
            capability_timeout_ms=int(services.probe.timeout_s * 1000),
            inject_token=_resolve_secret(services.probe.inject_token_env, required=False),
        )
        metric_tool = HttpDiagnosticMetricRunTool(
            metric_client,
            adapter_id=services.adapter_id,
            tested_system=services.target,
            track=services.track,
            level=level,
            metric_catalog=_registry_catalog(_resolve_registry_path(services.metric.registry_path)),
            sampling=dict(services.sampling),
            is_mock=False,
            policy=MetricTaskPolicy(
                poll_start_s=services.metric.poll_start_s,
                poll_max_s=services.metric.poll_max_s,
                total_timeout_s=services.metric.total_timeout_s,
                judge_timeout_s=services.metric.judge_timeout_s,
                max_retries=services.metric.max_retries,
            ),
        )
        dataset_tool = DatasetCatalogTool(
            dataset_transport, timeout_ms=int(services.dataset.timeout_s * 1000), is_mock=False,
        )
        writer = _EvidenceWriter(evidence_dir)
        registry, catalog = build_http_tools(probe, dataset_tool, metric_tool, evidence_writer=writer)
        probe_version = probe.probe_version()
        return LiveTooling(
            registry=registry,
            catalog=catalog,
            probe_version=probe_version,
            metric=metric_tool,
            dataset=dataset_tool,
            probe=probe,
            metric_client=metric_client,
            dataset_transport=dataset_transport,
        )
    except BaseException:
        metric_client.close()
        if dataset_transport is not None:
            dataset_transport.close()
        if probe is not None:
            probe.close()
        raise


__all__ = ["LiveTooling", "build_live_tools", "validate_services"]
