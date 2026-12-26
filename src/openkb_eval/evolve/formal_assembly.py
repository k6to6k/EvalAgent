"""Formal-service assembly, live binding and capability inspection.

The formal entrypoints (``formal_server.py`` and the release controller) must
bind the *real* shared-input diagnostic runner and the *real* retrieval-config
executor.  No capability is silently replaced by a mock or by a synthetic
scenario: the formal profile refuses to start until every required live
dependency is configured, reachable and bound to the actual running service.

The helpers here are shared by ``formal_server.py``, ``serve_agent.py`` and
``release/control.py`` so that capability checks, startup and health all read
the same binding.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from openkb_eval import version as version_module
from openkb_eval.agent_core.agent_settings import AgentSettings, load_agent_settings
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.anchor_qualification import expected_snapshot_for
from openkb_eval.evolve.entry_config import build_llm_config
from openkb_eval.evolve.live_services import validate_services
from openkb_eval.judge.calibration import calibration_to_dict, load_calibration

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SHARED_PATH_REL = "data/wiki_e2e/shared_v13.sqlite3"
DEFAULT_SHARED_RUN = "668a0062a83e4ceebeb9e8a48de4e6bc"
DEFAULT_RETRIEVAL_CONFIG_REL = "results/wiki_retrieval_config.json"
DEFAULT_AGENT_CONFIG_REL = "data/wiki_e2e/agent.yaml"


def _cap(capability: str, ok: bool, reason: str, **detail: Any) -> dict[str, Any]:
    return {"capability": capability, "available": bool(ok), "reason": reason, **detail}


def _optional(path: str | Path | None, label: str) -> dict[str, Any]:
    if not path:
        return _cap(label, False, "未配置")
    p = Path(path)
    if p.is_file():
        return _cap(label, True, "文件存在", path=str(p), sha256=hashlib.sha256(p.read_bytes()).hexdigest())
    return _cap(label, False, "文件不存在", path=str(p))


def _resolve(root: Path, value: str | Path | None) -> Path | None:
    if value is None or str(value).strip() == "":
        return None
    path = Path(value)
    return path.resolve() if path.is_absolute() else (root / path).resolve()


def resolve_runtime_binding(
    settings_path: str | Path,
    *,
    root: str | Path | None = None,
    target_id: str | None = None,
    retrieval_config_path: str | Path | None = None,
    shared_path: str | Path | None = None,
    shared_run: str | None = None,
    rules_path: str | Path | None = None,
    max_rounds: int = 3,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve every execution input once, then pass the same values to checks/runner.

    The returned mapping is the single source of truth used by capability
    inspection, the actual diagnostic runner and the retrieval executor.
    """
    root_path = Path(root).resolve() if root is not None else PROJECT_ROOT
    source = os.environ if env is None else env
    settings_file = Path(settings_path).resolve()
    settings = load_agent_settings(str(settings_file))
    selected_target = (target_id or settings.services.target or "").strip()
    if not selected_target:
        raise ConfigError("正式运行缺少目标系统", error_code="TARGET_NOT_CONFIGURED")
    if settings.services.target and selected_target != settings.services.target:
        raise ConfigError(
            f"启动目标 {selected_target} 与 agent 配置目标 {settings.services.target} 不一致",
            error_code="TARGET_MISMATCH",
        )
    adapter_id = (settings.services.adapter_id or "").strip()
    if not adapter_id:
        raise ConfigError("正式运行缺少适配器标识", error_code="ADAPTER_NOT_CONFIGURED")

    rules = _resolve(
        root_path,
        rules_path if rules_path is not None else settings.perception.rules_path,
    )
    if rules is None:
        raise ConfigError("正式运行缺少规则文件", error_code="RULES_NOT_CONFIGURED")

    # Precedence for the shared input: explicit CLI > dedicated environment
    # variables > agent.yaml > legacy built-in fallback.  The environment names
    # reuse the runner-side shared-input variable so a retest child and the
    # formal manager read the same database; the anchor has its own override so
    # an operator cannot accidentally keep an anchor from another database.
    shared_env = str(source.get("OPENKB_EVAL_AGENT_SHARED_DB") or "").strip()
    run_env = str(source.get("OPENKB_EVAL_AGENT_SHARED_RUN") or "").strip()
    shared_db_value = (
        shared_path
        if shared_path not in (None, "")
        else (shared_env or settings.services.history_db or None)
    )
    resolved_shared = _resolve(root_path, shared_db_value) or (root_path / DEFAULT_SHARED_PATH_REL).resolve()
    resolved_shared_run = (
        shared_run
        if shared_run not in (None, "")
        else (run_env or settings.services.history_run_code or DEFAULT_SHARED_RUN)
    )

    retrieval_raw = retrieval_config_path
    if retrieval_raw is None or str(retrieval_raw).strip() == "":
        retrieval_raw = source.get("OPENKB_RETRIEVAL_CONFIG") or (root_path / DEFAULT_RETRIEVAL_CONFIG_REL)
    resolved_retrieval = _resolve(root_path, retrieval_raw)

    rounds = int(max_rounds) if max_rounds is not None else 3
    if rounds < 1:
        raise ConfigError("max_rounds 必须为正整数", error_code="MAX_ROUNDS_INVALID")
    return {
        "root": root_path,
        "settings_path": settings_file,
        "settings": settings,
        "target_id": selected_target,
        "adapter_id": adapter_id,
        "rules_path": rules,
        "shared_path": resolved_shared,
        "shared_run": str(resolved_shared_run),
        "retrieval_config_path": resolved_retrieval,
        "max_rounds": rounds,
    }


def _binding_problem(binding: Mapping[str, Any]) -> str | None:
    if not Path(binding["settings_path"]).is_file():
        return "agent 配置不存在"
    if not Path(binding["rules_path"]).is_file():
        return "规则文件不存在"
    if not Path(binding["shared_path"]).is_file():
        return "共享输入库不存在"
    retrieval = binding.get("retrieval_config_path")
    if retrieval is None or not Path(retrieval).is_file():
        return "检索配置目标不存在"
    return None


def build_live_runner(binding: Mapping[str, Any]) -> Callable[..., Any]:
    """Return the real shared-input five-stage runner with explicit settings.

    The closure captures the resolved binding, so the runner actually receives
    the same target, shared DB, anchor, rules, round budget and evidence root
    that capability inspection checked.  There is no ``run_agent_diagnostics``
    fallback in this path.
    """
    problem = _binding_problem(binding)
    if problem is not None:
        raise ConfigError(
            f"真实诊断执行器无法绑定：{problem}", error_code="LIVE_RUNNER_BINDING_INVALID",
        )
    # Import lazily to keep the capability module importable without the
    # management layer (and to avoid a cycle with formal_server).
    from openkb_eval.evolve.management.service import run_shared_diagnostics

    settings_path = str(binding["settings_path"])
    shared_path = str(binding["shared_path"])
    shared_run_bound = str(binding["shared_run"])
    rules_path = str(binding["rules_path"])
    max_rounds = int(binding["max_rounds"])

    def bound_run_shared_diagnostics(
        connection: Any,
        *,
        run_code: str,
        adapter_id: int,
        baseline_run_id: int,
        level: str,
        evidence_dir: Path,
        llm_call_limit: int,
        shared_run: str | None = None,
        on_stage: Any | None = None,
    ) -> Any:
        """Execute the bound live diagnostics.

        ``shared_run`` may override the startup anchor only when the requested
        batch passes the server-side evidence-chain qualification.  A client
        choosing one of the A-side demo scenarios therefore cannot smuggle a
        constructed/evidence-less batch into formal execution.  ``on_stage``
        receives ``(stage, round, "start"|"end")`` callbacks for live progress.
        """
        evidence_root = Path(evidence_dir)
        evidence_root.mkdir(parents=True, exist_ok=True)
        incident_db = evidence_root / f"live-{run_code}-incidents.sqlite"
        requested = str(shared_run).strip() if isinstance(shared_run, str) else ""
        effective_shared_run = requested or shared_run_bound
        from openkb_eval.evolve.anchor_qualification import assess_formal_anchor

        assessment = assess_formal_anchor(
            shared_path, effective_shared_run,
            target_id=str(binding["target_id"]),
            adapter_code=str(binding["adapter_id"]),
            rules_path=rules_path,
        )
        if not assessment.eligible:
            detail = "；".join(assessment.reasons[:4]) or "未通过证据链核验"
            raise ConfigError(
                f"锚点批次 {effective_shared_run} 不具备正式执行资格（{assessment.kind}）：{detail}",
                error_code="LIVE_ANCHOR_INELIGIBLE",
            )
        return run_shared_diagnostics(
            connection,
            run_code=run_code,
            adapter_id=adapter_id,
            baseline_run_id=baseline_run_id,
            level=level,
            evidence_dir=evidence_root,
            llm_call_limit=llm_call_limit,
            settings_path=settings_path,
            rules_path=rules_path,
            shared_path=shared_path,
            shared_run=effective_shared_run,
            max_rounds=max_rounds,
            incident_db=incident_db,
            on_stage=on_stage,
            target_id=str(binding["target_id"]),
            retrieval_config_path=binding.get("retrieval_config_path"),
        )

    bound_run_shared_diagnostics.__name__ = "bound_run_shared_diagnostics"
    bound_run_shared_diagnostics.diagnostic_kind = "shared_live"  # type: ignore[attr-defined]
    bound_run_shared_diagnostics.binding = {  # type: ignore[attr-defined]
        "target_id": binding["target_id"],
        "adapter_id": binding["adapter_id"],
        "settings_path": settings_path,
        "rules_path": rules_path,
        "shared_path": shared_path,
        "shared_run": shared_run_bound,
        "max_rounds": max_rounds,
        "evidence_root": None,  # filled from the actual call argument at runtime
    }
    return bound_run_shared_diagnostics


def build_formal_router(
    binding: Mapping[str, Any],
    *,
    calibration_path: str | Path | None = None,
    redteam_dir: str | Path | None = None,
) -> Any:
    """Build the actual executor router registered for the running target."""
    from openkb_eval.evolve.change_executor_router import build_change_executor_router

    retrieval = binding.get("retrieval_config_path")
    if not controlled_retrieval_supported(str(binding.get("target_id") or "")):
        # FastGPT exposes no controlled retrieval-config read/write/rollback
        # protocol.  Do not register the local-JSON executor: a local file
        # write is not a remote effect and must not pass approval preflight.
        retrieval = None
    elif retrieval is not None and not Path(retrieval).is_file():
        retrieval = None
    router = build_change_executor_router(
        target_id=str(binding["target_id"]),
        calibration_path=calibration_path,
        redteam_dir=redteam_dir,
        retrieval_config_path=retrieval,
    )
    # Expose the declared authorization + effective settings to the shared
    # capability model / pre-signature checks.  This is read-only metadata;
    # it never makes an undeclared or unsupported change executable.
    settings = binding.get("settings")
    if settings is not None:
        router.authorized_targets = tuple(settings.services.authorized_targets or ())
        router.settings = settings
    return router


#: Explicit allowlist of targets for which a controlled local retrieval-config
#: consumer has been verified.  Everything else (FastGPT, aliases, new targets)
#: is denied by default: a local JSON write is not proof of a remote effect.
CONTROLLED_RETRIEVAL_TARGETS = frozenset({"wiki_zh"})


def controlled_retrieval_supported(target_id: str) -> bool:
    """Whether the target exposes a controlled retrieval-config change protocol.

    Only the locally verified Wiki consumer is allowlisted.  FastGPT
    (2026-12-21) exposes read-only query/retrieve/audit; there is no controlled
    config read/write/rollback or remote-consumption readback.  Default-deny
    avoids an alias such as ``fastgpt-eval`` silently re-enabling the local
    JSON executor.
    """
    return str(target_id or "").strip().lower() in CONTROLLED_RETRIEVAL_TARGETS


def _http_json(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 3.0,
) -> tuple[int, Any, str | None]:
    from openkb_eval.evolve.eval_provider_http_measurement import build_url_opener

    request = urllib.request.Request(url, headers={"Accept": "application/json", **(headers or {})})
    # 本地回环直连禁代理；Tailnet (100.64.0.0/10) 按 OPENKB_EVAL_TAILSCALE_PROXY 定向路由。
    opener = build_url_opener(url)
    try:
        with opener.open(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            raw = response.read(2_000_000)
        try:
            return int(status), json.loads(raw.decode("utf-8")), None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return int(status), None, "响应不是合法 JSON"
    except urllib.error.HTTPError as exc:
        return int(exc.code), None, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001 - capability probe never masks the reason
        return 0, None, f"{type(exc).__name__}: {str(exc)[:160]}"


def _service_token(settings: AgentSettings, env_name: str) -> str:
    return os.environ.get(env_name or "", "").strip()


def _probe_capability(settings: AgentSettings, target_id: str) -> dict[str, Any]:
    name = "probe"
    base = (settings.services.probe.base_url or "").strip().rstrip("/")
    token = _service_token(settings, settings.services.probe.token_env)
    if not base or not token:
        return _cap(name, False, "探针地址或令牌环境变量未配置", base_url=base or None)
    kb = str(getattr(settings.services.probe, "kb", "") or "").strip()
    headers = {"Authorization": f"Bearer {token}"}
    if kb:
        # kb is optional and independent from the target identity.  FastGPT
        # (fg_whitebox) uses the default dataset; do not send target_id as kb.
        headers["X-OpenKB-KB"] = kb
    url = base + "/probe/v1/capability"
    status, data, error = _http_json(
        url, headers=headers,
        timeout=max(1.0, min(float(settings.services.probe.timeout_s or 30.0), 30.0)),
    )
    if status != 200 or not isinstance(data, dict):
        if status in (401, 403):
            return _cap(name, False, f"探针鉴权失败：HTTP {status}", url=url)
        return _cap(name, False, f"探针不可用：{error or status}", url=url)
    if data.get("ok") is False:
        detail = data.get("error") or data.get("message") or "unknown"
        return _cap(name, False, f"探针返回失败：{str(detail)[:120]}", url=url)
    body = data["data"] if data.get("ok") is True and isinstance(data.get("data"), dict) else data
    if not isinstance(body, dict):
        return _cap(name, False, "探针返回格式无效", url=url)
    kbs = [str(item) for item in (body.get("kbs") or [])]
    backend = str(body.get("backend") or "")
    extra = body.get("extra") if isinstance(body.get("extra"), Mapping) else {}
    explicit_target = (
        body.get("target") or body.get("target_id") or body.get("sut")
        or extra.get("target") or extra.get("target_id") or extra.get("sut")
    )
    if isinstance(explicit_target, dict):
        explicit_target = explicit_target.get("name")
    adapter_name = (
        body.get("name") or body.get("adapter_id")
        or extra.get("name") or extra.get("adapter_id")
    )
    expected_adapter = str(settings.services.adapter_id or "")
    if explicit_target and str(explicit_target) != target_id:
        return _cap(
            name, False, f"探针自述目标 {explicit_target} 与正式配置 {target_id} 不一致",
            target=str(explicit_target), kbs=kbs, backend=backend, url=url,
        )
    if adapter_name and expected_adapter and str(adapter_name) != expected_adapter:
        return _cap(
            name, False,
            f"探针自述适配器 {adapter_name} 与正式配置 {expected_adapter} 不一致",
            adapter=str(adapter_name), kbs=kbs, backend=backend, url=url,
        )
    if kb and kbs and kb not in kbs:
        return _cap(name, False, f"探针未绑定显式 kb {kb}", kbs=kbs, backend=backend, url=url)
    # Target identity must be verifiable from at least one explicit signal.
    # Do not infer it from a batch prefix or from "the service answered 200".
    identity_evidence: list[str] = []
    if explicit_target and str(explicit_target) == target_id:
        identity_evidence.append("target")
    if adapter_name and expected_adapter and str(adapter_name) == expected_adapter:
        identity_evidence.append("adapter")
    if target_id in kbs:
        identity_evidence.append("kbs.target")
    if kb and kb in kbs:
        identity_evidence.append("kbs.kb")
    default_kb = str(body.get("default_kb") or "")
    if target_id != "fastgpt" and default_kb and default_kb == target_id:
        # Legacy Wiki probe echoes its single bound kb as default_kb.
        identity_evidence.append("default_kb")
    if not identity_evidence:
        return _cap(
            name, False,
            "探针 capability 未回显可核验的目标/适配器标识（target、name/adapter_id、kbs 均未命中）；"
            "不得据其判定正式就绪，需评测侧在 8110 capability 回显 fg_whitebox 或 fastgpt",
            kbs=kbs, default_kb=default_kb or None, backend=backend, url=url,
        )
    return _cap(
        name, True, "探针可达且返回目标能力", url=url, backend=backend, kind="probe_service",
        kbs=kbs, kb=kb or None,
        adapter_name=str(adapter_name) if adapter_name else None,
        identity_evidence=identity_evidence,
        probe_version=body.get("probe_version") or data.get("probe_version"),
    )


def _service_root(base: str) -> str:
    """Return the service origin for a base URL that may end in ``/api/v1``."""
    cleaned = base.rstrip("/")
    return cleaned[:-7] if cleaned.endswith("/api/v1") else cleaned


def _llm_origin(base: str) -> str:
    """Origin of an OpenAI-compatible base URL (``.../v1`` or ``.../api/v1``)."""
    cleaned = base.rstrip("/")
    if cleaned.endswith("/api/v1"):
        return cleaned[:-7]
    if cleaned.endswith("/v1"):
        return cleaned[:-3]
    return cleaned


def _provider_health(
    settings: AgentSettings, base: str, *, timeout: float = 3.0,
) -> tuple[dict[str, Any] | None, tuple[int, Any, str | None]]:
    """Detect the generic Eval Provider and verify its identity when present.

    Returns ``(health, raw)`` where ``health`` is non-None only when
    ``/healthz`` identifies a generic Provider and its target/adapter/track and
    dataset version match this formal configuration.  A provider does **not**
    promise ``/tasks/list`` or ``/v1/models``; probe by provider type instead.
    """
    root = _service_root(base)
    token = _service_token(settings, settings.services.metric.token_env)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    status, data, error = _http_json(root + "/healthz", headers=headers, timeout=timeout)
    raw = (status, data, error)
    if status != 200 or not isinstance(data, dict):
        return None, raw
    if data.get("provider") != "openkb-eval-generic":
        return None, raw
    problems: list[str] = []
    if data.get("target_id") != (settings.services.target or ""):
        problems.append(f"target_id={data.get('target_id')} 与配置 {settings.services.target} 不一致")
    if settings.services.adapter_id and data.get("adapter_id") != settings.services.adapter_id:
        problems.append(f"adapter_id={data.get('adapter_id')} 与配置 {settings.services.adapter_id} 不一致")
    if settings.services.track and data.get("track") != settings.services.track:
        problems.append(f"track={data.get('track')} 与配置 {settings.services.track} 不一致")
    expected = expected_snapshot_for(settings.services.target)
    if expected.get("dataset_version") and data.get("dataset_version") != expected["dataset_version"]:
        problems.append(
            f"dataset_version={data.get('dataset_version')} 与冻结版本 {expected['dataset_version']} 不一致"
        )
    if problems:
        return {"_problems": problems, "raw": data}, raw
    return dict(data), raw


def _dataset_capability(settings: AgentSettings) -> dict[str, Any]:
    name = "dataset"
    base = (settings.services.dataset.base_url or "").strip().rstrip("/")
    if not base:
        return _cap(name, False, "Dataset 服务地址未配置")
    headers: dict[str, str] = {}
    token = _service_token(settings, settings.services.dataset.token_env)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    timeout = max(1.0, min(float(settings.services.dataset.timeout_s or 5.0), 15.0))
    provider, raw = _provider_health(settings, base, timeout=timeout)
    if provider is not None and "_problems" in provider:
        return _cap(
            name, False, "Eval Provider 身份/版本不匹配：" + "；".join(provider["_problems"]),
            provider="openkb-eval-generic", url=_service_root(base) + "/healthz",
        )
    if provider is not None:
        root = _service_root(base)
        catalog_url = root + "/api/v1/datasets/catalog"
        status2, data2, error2 = _http_json(catalog_url, headers=headers, timeout=timeout)
        if status2 != 200 or not isinstance(data2, dict) or data2.get("code") != 0:
            return _cap(
                name, False, f"Eval Provider catalog 不可达：{error2 or status2}",
                kind="provider", url=catalog_url,
            )
        items = (data2.get("data") or {}).get("items") or []
        by_id = {str(item.get("dataset_id")): item for item in items if isinstance(item, dict)}
        expected = expected_snapshot_for(settings.services.target)
        for code in expected.get("datasets") or ():
            item = by_id.get(code)
            if item is None:
                return _cap(name, False, f"Eval Provider catalog 缺少数据集 {code}", kind="provider")
            if expected.get("dataset_version") and item.get("version") != expected["dataset_version"]:
                return _cap(
                    name, False,
                    f"Eval Provider 数据集 {code} 版本 {item.get('version')} 与冻结版本不一致",
                    kind="provider",
                )
        return _cap(
            name, True, "Eval Provider 健康且目录/版本匹配（通用 Provider，按历史结果读取）",
            kind="provider", provider="openkb-eval-generic", url=catalog_url,
            target_id=provider.get("target_id"), adapter_id=provider.get("adapter_id"),
            track=provider.get("track"), dataset_version=provider.get("dataset_version"),
            catalog_items=len(items),
        )
    status, data, error = _http_json(base + "/healthz", headers=headers)
    if status == 200 and isinstance(data, dict) and data.get("code") == 0:
        return _cap(name, True, "Dataset 服务健康", url=base + "/healthz", kind="generic")
    status2, data2, error2 = _http_json(base + "/api/v1/datasets/catalog", headers=headers)
    if status2 == 200 and isinstance(data2, dict) and data2.get("code") == 0:
        return _cap(name, True, "Dataset 目录接口可达", url=base + "/api/v1/datasets/catalog", kind="generic")
    return _cap(name, False, f"Dataset 服务不可用：{error or error2 or status}", url=base)


def _metric_capability(settings: AgentSettings) -> dict[str, Any]:
    name = "metric"
    base = (settings.services.metric.base_url or "").strip().rstrip("/")
    if not base:
        return _cap(name, False, "Metric 地址未配置", base_url=None)
    token_env = settings.services.metric.token_env
    token = _service_token(settings, token_env)
    if token_env and not token:
        return _cap(
            name, False, f"Metric 令牌环境变量未配置：{token_env}", base_url=base,
        )
    timeout = max(1.0, min(float(settings.services.metric.timeout_s or 10.0), 15.0))
    provider, raw = _provider_health(settings, base, timeout=timeout)
    if provider is not None and "_problems" in provider:
        return _cap(
            name, False, "Eval Provider 身份/版本不匹配：" + "；".join(provider["_problems"]),
            kind="provider", url=_service_root(base) + "/healthz",
        )
    if provider is not None:
        root = _service_root(base)
        # Probe an actual provider read endpoint.  ``/tasks/list`` is not part
        # of the provider contract and a 404 there must not be treated as a
        # healthy metric service.  An empty cases list is allowed only as a
        # provider capability fact, never as evidence of a fresh measurement.
        cases_url = root + "/api/v1/metrics/recall_in_domain/cases/list"
        status, data, error = _http_json(
            cases_url,
            headers={"Authorization": f"Bearer {token}"} if token else {},
            timeout=timeout,
        )
        if status != 200 or not isinstance(data, dict):
            return _cap(
                name, False, f"Eval Provider 指标读取端点不可用：{error or status}",
                kind="provider", url=cases_url,
            )
        items = data.get("items")
        if not isinstance(items, list):
            return _cap(name, False, "Eval Provider 指标读取返回格式无效", kind="provider", url=cases_url)
        provider_fresh = bool(provider.get("fresh_measurement") is True)
        return _cap(
            name, True,
            (
                "Eval Provider 健康且声明支持 fresh_measurement（需串行调用；观察态样本不足 200 不得出灯）"
                if provider_fresh else
                "Eval Provider 健康且指标端点可达（仅历史/已存结果，不构成新复测）"
            ),
            kind="provider", provider="openkb-eval-generic", url=cases_url,
            target_id=provider.get("target_id"), adapter_id=provider.get("adapter_id"),
            dataset_version=provider.get("dataset_version"),
            tasks_list_supported=False, cases_count=len(items),
            fresh_measurement=provider_fresh,
            note=(
                "通用 Provider 声明支持 fresh_measurement（如公司库 8901），"
                "单次结果仍须按样本量/qualification 判断，不自动代表正式达标"
                if provider_fresh else
                "通用 Provider 按 profile/任务等级/题卷版本读取已存结果，不重算；不能据此签署新复测"
            ),
        )
    url = base + "/tasks/list?limit=1"
    status, data, error = _http_json(url, headers={"Authorization": f"Bearer {token}"})
    if status == 200 and isinstance(data, dict):
        return _cap(name, True, "Metric 服务可达且令牌被接受", url=url, kind="metric_service")
    if status == 404:
        return _cap(
            name, False,
            "Metric 服务未提供 tasks/list（404）；若是通用 Eval Provider，请核对 profile/目标后按 Provider 探活",
            url=url,
        )
    return _cap(name, False, f"Metric 服务不可用或鉴权失败：{error or status}", url=url)


def _llm_capability(settings: AgentSettings) -> dict[str, Any]:
    name = "llm"
    try:
        llm = build_llm_config(settings)
    except ConfigError as exc:
        return _cap(name, False, str(exc)[:400])
    base = (llm.base_url or "").strip().rstrip("/")
    if not base or "example" in base:
        return _cap(name, False, "模型地址仍为示例域名", model=llm.model)
    url = base + "/models"
    status, data, error = _http_json(
        url, headers={"Authorization": f"Bearer {llm.api_key}"}, timeout=8.0,
    )
    if status == 200 and isinstance(data, (dict, list)):
        models = data.get("data", []) if isinstance(data, dict) else data
        model_ids = [m.get("id") for m in models if isinstance(m, dict)]
        return _cap(
            name, True, "模型端点可达且鉴权通过", endpoint=base, model=llm.model,
            models_count=len(model_ids), model_listed=llm.model in model_ids,
        )
    if status in (401, 403):
        return _cap(name, False, f"模型端点鉴权失败：HTTP {status}", endpoint=base, model=llm.model)
    # 8090 gateway is OpenAI-compatible for /v1 but does not promise
    # /v1/models.  A 404/405 there is not by itself an outage: verify its
    # documented /health endpoint instead, while never claiming model
    # enumeration was available.
    if status in (404, 405):
        health_url = _llm_origin(base) + "/health"
        status_h, data_h, _error_h = _http_json(
            health_url, headers={"Authorization": f"Bearer {llm.api_key}"}, timeout=8.0,
        )
        healthy = status_h == 200 and isinstance(data_h, dict) and (
            data_h.get("status") in ("ok", "healthy") or data_h.get("ok") is True
        )
        if healthy:
            return _cap(
                name, True, "模型网关 /health 可达；/v1/models 未承诺（未做模型枚举）",
                endpoint=base, model=llm.model, health_url=health_url,
                models_endpoint_available=False,
            )
        return _cap(
            name, False,
            f"模型网关 /v1/models 不可用（{status}），/health 也不可达（{status_h}）",
            endpoint=base, model=llm.model, health_url=health_url,
        )
    return _cap(
        name, False, f"模型端点不可用：{error or status}", endpoint=base, model=llm.model,
    )


def _shared_input_capability(binding: Mapping[str, Any]) -> dict[str, Any]:
    shared = Path(binding["shared_path"])
    anchor = str(binding["shared_run"])
    if not shared.is_file():
        return _cap("real_data", False, "共享输入库不存在", database_path=str(shared), run_code=anchor)
    try:
        from openkb_eval.evolve.anchor_qualification import assess_formal_anchor
        from openkb_eval.evolve.rules import FileRuleRepository
        from openkb_eval.evolve.shared_input import load_shared_batch

        assessment = assess_formal_anchor(
            shared, anchor,
            target_id=str(binding["target_id"]),
            adapter_code=binding.get("adapter_id"),
            rules_path=binding["rules_path"],
        )
        if not assessment.eligible:
            return _cap(
                "real_data", False,
                "锚点批次未通过正式证据链核验（" + "；".join(assessment.reasons[:4]) + "）",
                database_path=str(shared), run_code=anchor,
                anchor_kind=assessment.kind, anchor_reasons=assessment.reasons[:12],
                datasets=assessment.datasets, evidence_refs=assessment.evidence_refs,
            )
        comparability: dict[str, Any] | None = None
        if str(binding["target_id"]) == "fastgpt":
            from openkb_eval.evolve.fastgpt_comparability import assess_fastgpt_run

            comp = assess_fastgpt_run(shared, anchor, root=PROJECT_ROOT)
            comparability = {
                "classification": comp.classification,
                "formal_scoring_eligible": comp.formal_scoring_eligible,
                "reasons": comp.reasons[:12],
            }
            if not comp.formal_scoring_eligible:
                return _cap(
                    "real_data", False,
                    f"FastGPT 输入不满足正式可比性（{comp.classification}）："
                    + "；".join(comp.reasons[:4]),
                    database_path=str(shared), run_code=anchor,
                    anchor_kind=assessment.kind, comparability=comparability,
                )
        ruleset = FileRuleRepository(str(binding["rules_path"]), default_window=1).load_active()
        if ruleset.is_example:
            return _cap("real_data", False, "规则文件仍为示例规则", path=str(binding["rules_path"]))
        batch = load_shared_batch(shared, anchor, ruleset)
        samples = tuple(batch.perception_input.metric_samples)
        measurable = [
            sample for sample in samples
            if sample.values and sample.values[-1] is not None
            and sample.result_statuses and sample.result_statuses[-1] == "MEASURABLE"
        ]
        if not samples:
            return _cap("real_data", False, "锚点批次没有可感知指标", run_code=anchor, points=len(batch.points))
        if not measurable:
            return _cap(
                "real_data", False, "锚点批次没有 MEASURABLE 指标，不能真实立案",
                run_code=anchor, points=len(batch.points),
                statuses=[list(sample.result_statuses) for sample in samples],
            )
        if batch.perception_input.is_mock or batch.perception_input.target_id != binding["target_id"]:
            return _cap(
                "real_data", False, "锚点批次为模拟或目标不一致",
                run_code=anchor, target=batch.perception_input.target_id,
            )
        return _cap(
            "real_data", True, "真实共享输入库与锚点可读且产生可测指标",
            database_path=str(shared), run_code=anchor, points=len(batch.points),
            anchor_kind=assessment.kind, datasets=assessment.datasets,
            evidence_refs=assessment.evidence_refs,
            comparability=comparability,
            recomputed_metrics=[
                {key: metric.get(key) for key in
                 ("metric", "stored_value", "recomputed_value", "recomputed_hits", "recomputed_cases")}
                for metric in assessment.metrics
            ],
            measurable_metrics=[sample.metric_id for sample in measurable],
            sources=[sample.result_statuses[-1] for sample in measurable],
            is_mock=batch.perception_input.is_mock,
        )
    except Exception as exc:  # noqa: BLE001 - unavailable input is an explicit missing capability
        return _cap(
            "real_data", False, f"共享输入或锚点不可用：{type(exc).__name__}: {str(exc)[:220]}",
            database_path=str(shared), run_code=anchor,
        )


def _retrieval_capability(binding: Mapping[str, Any], executor_names: tuple[str, ...] | None) -> list[dict[str, Any]]:
    capabilities: list[dict[str, Any]] = []
    path = binding.get("retrieval_config_path")
    target = str(binding["target_id"])
    if not controlled_retrieval_supported(target):
        return [
            _cap(
                "retrieval_config", False,
                "FastGPT 无受控检索配置读取/写入/撤销接口；本地 JSON 写入不代表远端生效",
                target=target, path=str(path) if path else None,
            ),
            _cap(
                "retrieval_executor", False,
                "FastGPT 无受控变更执行器；不得以本地 JSON 写入或 inject/rollback 冒充检索配置变更",
                target=target, registered_components=list(executor_names or ()),
            ),
        ]
    if path is None:
        capabilities.append(_cap("retrieval_config", False, "未解析到检索配置目标"))
    else:
        p = Path(path)
        if not p.is_file():
            capabilities.append(_cap("retrieval_config", False, "检索配置目标不存在", path=str(p)))
        else:
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(doc, dict):
                    raise ValueError("not an object")
                capabilities.append(_cap(
                    "retrieval_config", True, "检索配置目标存在且为 JSON 对象",
                    path=str(p), sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
                ))
            except Exception as exc:  # noqa: BLE001
                capabilities.append(_cap(
                    "retrieval_config", False, f"检索配置目标无效：{type(exc).__name__}",
                    path=str(p),
                ))
    if executor_names is None:
        capabilities.append(_cap("retrieval_executor", False, "未检查实际路由器，执行器绑定未知"))
    elif "retrieval" in executor_names:
        capabilities.append(_cap(
            "retrieval_executor", True, f"实际路由器已注册 retrieval 执行器（目标 {target}）",
            registered_components=list(executor_names),
        ))
    else:
        capabilities.append(_cap(
            "retrieval_executor", False, "实际路由器未注册 retrieval 执行器",
            registered_components=list(executor_names),
        ))
    return capabilities


def inspect_formal_capabilities(
    *,
    config_path: str | Path | None,
    handoff_db: str | Path,
    accounts: dict[str, dict[str, str]],
    approvers: tuple[Any, ...],
    calibration_path: str | Path | None = None,
    judge_consumer_url: str | None = None,
    target_id: str | None = None,
    retrieval_config_path: str | Path | None = None,
    shared_path: str | Path | None = None,
    shared_run: str | None = None,
    rules_path: str | Path | None = None,
    max_rounds: int = 3,
    runner: Callable[..., Any] | None = None,
    executor_names: tuple[str, ...] | None = None,
    async_diagnostics: bool | None = None,
    retest_config_path: str | Path | None = None,
    baseline_report: dict[str, Any] | None = None,
    measurement_wiring: Mapping[str, Any] | None = None,
    live_service_check: bool = True,
) -> dict[str, Any]:
    """Inspect configuration, actual injected binding and reachable dependencies.

    When ``config_path`` is missing the function retains the historical
    fail-closed shape (all live capabilities unavailable).  When a config is
    present it checks the actual runner/router arguments and network reachability
    of Probe/Dataset/Metric/LLM/judge consumer; configuration presence alone is
    never reported as live readiness.
    """
    capabilities: list[dict[str, Any]] = []
    db = _optional(handoff_db, "handoff_db")
    capabilities.append(db)
    roles = {item.role for item in approvers}
    identity_ok = len(approvers) >= 2 and len(roles) >= 2
    capabilities.append(_cap(
        "server_identity", identity_ok,
        "服务端账号认证可用" if identity_ok else "至少需要两个不同角色的服务端审批账号",
        approvers=len(approvers), roles=sorted(roles),
    ))
    calibration = _optional(calibration_path, "judge_calibration_target")
    capabilities.append(calibration)
    calibration_state: dict[str, Any] | None = None
    if calibration_path and calibration["available"]:
        try:
            state = calibration_to_dict(load_calibration(calibration_path))
            calibration_state = state
            capabilities.append(_cap("judge_calibration_state", True, "校准状态结构有效",
                                     judge_version=state["judge_version"], prompt_version=state["prompt_version"]))
        except Exception as exc:
            capabilities.append(_cap("judge_calibration_state", False, f"校准状态无效：{type(exc).__name__}", detail=str(exc)[:200]))
    else:
        capabilities.append(_cap("judge_calibration_state", False, "校准目标不可用"))

    if not judge_consumer_url:
        # The local consumer may be importable, but a formal capability still
        # needs an explicitly configured, reachable endpoint.
        capabilities.append(_cap("judge_consumer", False, "未配置裁判校准消费端地址"))
    else:
        try:
            url = judge_consumer_url.rstrip("/") + "/health"
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=3) as response:
                status_code = getattr(response, "status", None) or response.getcode()
                data = json.loads(response.read().decode("utf-8"))
            expected = calibration_state.get("judge_version") if calibration_state else None
            expected_prompt = calibration_state.get("prompt_version") if calibration_state else None
            observed = data.get("judge_version")
            observed_prompt = data.get("prompt_version")
            healthy = status_code == 200 and data.get("status") == "ok"
            same = (
                healthy and expected is not None and observed == expected
                and expected_prompt is not None and observed_prompt == expected_prompt
            )
            if same:
                reason = "消费端可达且读取版本与校准目标一致"
            elif not healthy:
                detail = data.get("code") or data.get("error") or data.get("status") or "unknown"
                reason = f"消费端可达但状态非 ok：{str(detail)[:80]}"
            elif expected is None or expected_prompt is None:
                reason = "消费端可达但缺少有效校准目标，无法核对版本"
            elif observed != expected:
                reason = "消费端可达但 judge_version 与校准目标不一致"
            else:
                reason = "消费端可达但 prompt_version 与校准目标不一致"
            capabilities.append(_cap(
                "judge_consumer", same, reason,
                url=judge_consumer_url, observed_version=observed, expected_version=expected,
                observed_prompt_version=observed_prompt, expected_prompt_version=expected_prompt,
                consumer_status=data.get("status"),
                observed_sha256=data.get("sha256"), expected_sha256=calibration.get("sha256"),
            ))
        except Exception as exc:
            capabilities.append(_cap("judge_consumer", False, f"消费端不可达：{type(exc).__name__}", url=judge_consumer_url))

    if not config_path or not Path(config_path).is_file():
        capabilities.append(_cap("agent_config", False, "正式 agent 配置未提供或不存在"))
        for name in ("live_runner", "probe", "dataset", "metric", "llm", "real_data", "rules",
                     "retrieval_config", "retrieval_executor", "diagnostic_runner",
                     "async_diagnostics", "fresh_measurement", "retest_config", "baseline"):
            capabilities.append(_cap(name, False, "缺正式 agent 配置"))
        return _summary(capabilities)

    try:
        settings: AgentSettings = load_agent_settings(str(config_path))
        if target_id:
            settings = replace(settings, services=replace(settings.services, target=target_id))
    except Exception as exc:
        capabilities.append(_cap("agent_config", False, f"配置无效：{type(exc).__name__}", detail=str(exc)[:300]))
        return _summary(capabilities)
    capabilities.append(_cap("agent_config", True, "配置已加载", version=version_module.__version__))
    binding: dict[str, Any] | None = None
    try:
        binding = resolve_runtime_binding(
            config_path, target_id=target_id, retrieval_config_path=retrieval_config_path,
            shared_path=shared_path, shared_run=shared_run, rules_path=rules_path,
            max_rounds=max_rounds,
        )
    except Exception as exc:
        capabilities.append(_cap("live_binding", False, f"运行绑定解析失败：{type(exc).__name__}: {str(exc)[:220]}"))
    if binding is not None:
        capabilities.append(_cap(
            "live_binding", True, "正式目标、共享锚点、规则、轮次与检索配置已绑定",
            target_id=binding["target_id"], adapter_id=binding["adapter_id"],
            rules_path=str(binding["rules_path"]), shared_path=str(binding["shared_path"]),
            shared_run=binding["shared_run"], max_rounds=binding["max_rounds"],
            retrieval_config_path=str(binding.get("retrieval_config_path")),
        ))
    else:
        capabilities.append(_cap("live_binding", False, "缺少可解析的运行绑定"))
        # Synthesize the missing map using the raw config so the report remains
        # useful and fail-closed.
        raw = {"target_id": settings.services.target, "rules_path": settings.perception.rules_path,
               "shared_path": settings.services.history_db, "shared_run": settings.services.history_run_code}
        binding = raw

    rules_path_resolved = binding.get("rules_path")
    rules_ok = (
        isinstance(rules_path_resolved, Path)
        and rules_path_resolved.is_file()
        and "example" not in rules_path_resolved.name
    )
    capabilities.append(_cap(
        "rules", rules_ok, "非示例规则文件存在" if rules_ok else "需配置非示例规则文件",
        path=str(rules_path_resolved or ""),
    ))

    capabilities.append(_shared_input_capability(binding))
    capabilities.extend(_retrieval_capability(binding, executor_names))

    # Actual runner binding: the closure must be the shared live runner, async,
    # and must carry the binding that was checked above.
    runner_kind = getattr(runner, "diagnostic_kind", None) if callable(runner) else None
    runner_ok = callable(runner) and runner_kind == "shared_live" and bool(async_diagnostics)
    capabilities.append(_cap(
        "diagnostic_runner", runner_ok,
        "已实际注入共享输入真实诊断执行器" if runner_ok else "未注入真实共享输入执行器或未异步执行",
        runner=getattr(runner, "__name__", None) if runner is not None else None,
        diagnostic_kind=runner_kind, async_diagnostics=async_diagnostics,
        bound_shared_run=(getattr(runner, "binding", {}) or {}).get("shared_run") if callable(runner) else None,
    ))
    capabilities.append(_cap(
        "async_diagnostics", bool(async_diagnostics), "诊断以异步后台线程执行" if async_diagnostics else "未启用异步诊断",
    ))
    capabilities.append(_cap(
        "live_runner", runner_ok, "真实执行器已绑定" if runner_ok else "执行器未绑定或不是真实共享 runner",
    ))

    # Reachability checks: config presence is not readiness.
    if live_service_check:
        probe_cap = _probe_capability(
            settings, str(binding.get("target_id") or settings.services.target),
        )
        dataset_cap = _dataset_capability(settings)
        metric_cap = _metric_capability(settings)
        llm_cap = _llm_capability(settings)
        capabilities.extend([probe_cap, dataset_cap, metric_cap, llm_cap])
        if measurement_wiring is not None:
            wired = bool(measurement_wiring.get("wired"))
            runner_ok = bool(measurement_wiring.get("runner_ok"))
            wired_kind = str(measurement_wiring.get("provider_kind") or "report_store_runner")
            baseline_ok = bool(baseline_report and baseline_report.get("qualified"))
            provider_fresh = bool(
                metric_cap.get("available") and metric_cap.get("kind") == "provider"
                and metric_cap.get("fresh_measurement") is True
            )
            http_provider_fresh = bool(
                wired and wired_kind == "eval_provider_http" and provider_fresh and baseline_ok
            )
            runner_fresh = bool(
                wired_kind != "eval_provider_http"
                and probe_cap.get("available") and wired and runner_ok and baseline_ok
            )
            fresh = bool(http_provider_fresh or runner_fresh)
            probe_url_label = (settings.services.probe.base_url or "").strip() or "目标探针"
            reasons = []
            if wired_kind != "eval_provider_http" and not probe_cap.get("available"):
                reasons.append(f"探针不可达（{probe_url_label}）")
            if not wired:
                reasons.append("未装配真实新测量 provider：" + str(measurement_wiring.get("error") or "unknown"))
            if wired_kind != "eval_provider_http" and not runner_ok:
                reasons.append("Runner 缺少身份 flags / fg_whitebox / --metric-ids 能力")
            if wired_kind == "eval_provider_http" and not provider_fresh:
                reasons.append("8901 新测量 Provider 不可达或未声明 fresh_measurement=true")
            if not baseline_ok:
                reasons.append("前测基线尚未通过资格检查")
            if http_provider_fresh:
                fresh_msg = (
                    "已装配 8901 HTTP 新测量执行器（串行租约锁 + 认可基线 + 落库/共享库回写；"
                    "样本不足 200 仍仅作 observation，不出灯）"
                )
                fresh_source = "eval_provider_http"
                fresh_kind = "eval_provider_http"
            elif runner_fresh:
                fresh_msg = f"已装配真实 Runner 新测量：{probe_url_label} 探针 + 认可基线 + 独立落库/回读"
                fresh_source = "formal_entry_runner"
                fresh_kind = "report_store_runner"
            else:
                fresh_msg = "新测量暂不可用：" + "；".join(reasons)
                fresh_source = wired_kind if wired_kind == "eval_provider_http" else "formal_entry_runner"
                fresh_kind = wired_kind
            capabilities.append(_cap(
                "fresh_measurement", fresh,
                fresh_msg,
                source=fresh_source,
                provider_kind=fresh_kind,
                runner_ok=runner_ok,
                baseline_accepted=bool(
                    baseline_report and (baseline_report.get("acceptance") or {}).get("matched")
                ),
                measurement_wiring=dict(measurement_wiring),
                metric_provider_kind=metric_cap.get("kind"),
                note="与只读历史 Provider（如 8900）分开；不改变指标口径/K/门槛",
            ))
        else:
            fresh = bool(metric_cap.get("available") and metric_cap.get("fresh_measurement", True))
            capabilities.append(_cap(
                "fresh_measurement", fresh,
                "指标来源可产生新测量" if fresh else
                "指标来源仅回放已存结果（通用 Eval Provider 按 profile/版本读取历史），不能作为新复测或收益证据",
                metric_kind=metric_cap.get("kind"),
                fresh_measurement=metric_cap.get("fresh_measurement"),
            ))
    else:
        for name in ("probe", "dataset", "metric", "llm"):
            capabilities.append(_cap(name, False, "跳过实时可用性探测"))
        capabilities.append(_cap("fresh_measurement", False, "跳过实时可用性探测"))

    # Retest configuration and baseline qualification.  A formal profile needs
    # a real, qualified baseline before implementation; the default shipped
    # 009 diagnostic config is intentionally rejected here.
    retest_path = Path(retest_config_path) if retest_config_path else None
    if retest_path is None:
        capabilities.append(_cap("retest_config", False, "未配置恢复复测"))
        capabilities.append(_cap("baseline", False, "未配置复测基线"))
    elif not retest_path.is_file():
        capabilities.append(_cap("retest_config", False, "复测配置文件不存在", path=str(retest_path)))
        capabilities.append(_cap("baseline", False, "复测配置不存在，无法校验基线"))
    else:
        try:
            cfg = json.loads(retest_path.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict):
                raise ValueError("not an object")
            capabilities.append(_cap(
                "retest_config", True, "复测配置已加载",
                kind=str(cfg.get("kind") or "http"), path=str(retest_path),
                baseline_task_id=cfg.get("baseline_task_id"),
                baseline_batch_id=cfg.get("baseline_batch_id"),
                metric_ids=list(cfg.get("metric_ids") or []),
            ))
        except Exception as exc:  # noqa: BLE001
            capabilities.append(_cap("retest_config", False, f"复测配置无效：{type(exc).__name__}", path=str(retest_path)))
        if baseline_report is not None:
            ok = bool(baseline_report.get("qualified"))
            capabilities.append(_cap(
                "baseline", ok,
                "基线资格校验通过" if ok else "基线资格校验未通过：" + ", ".join(
                    str(item) for item in (baseline_report.get("reasons") or [])[:6]
                ),
                report=baseline_report,
            ))
        else:
            capabilities.append(_cap("baseline", False, "基线资格尚未校验"))
    return _summary(capabilities)


def _summary(capabilities: list[dict[str, Any]]) -> dict[str, Any]:
    required = (
        "handoff_db", "server_identity", "agent_config", "live_binding", "rules",
        "real_data", "probe", "dataset", "metric", "llm", "live_runner",
        "diagnostic_runner", "async_diagnostics", "fresh_measurement", "retrieval_config",
        "retrieval_executor", "retest_config", "baseline", "judge_consumer",
        "judge_calibration_target", "judge_calibration_state",
    )
    by_name = {item["capability"]: item for item in capabilities}
    missing = [name for name in required if not by_name.get(name, {}).get("available")]
    return {
        "version": version_module.__version__,
        "ready": not missing,
        "missing": missing,
        "capabilities": capabilities,
    }


# ---------------------------------------------------------------------------
# Empty formal runtime catalog (never business fixtures)
# ---------------------------------------------------------------------------

def ensure_runtime_catalog(
    connection: Any,
    *,
    root: str | Path | None = None,
    config_path: str | Path | None = None,
) -> dict[str, int]:
    """Seed only the target/adapter/dataset/metric catalog for an empty DB.

    No run, event, loop, evidence, proposal, approval or archive row is ever
    created here.  This is what lets the authenticated page start a *new* run
    against an otherwise empty business database.
    """
    root_path = Path(root).resolve() if root is not None else PROJECT_ROOT
    config_file = Path(config_path) if config_path else root_path / DEFAULT_AGENT_CONFIG_REL
    settings = load_agent_settings(str(config_file))
    now = datetime.now(timezone.utc).isoformat()
    target = (settings.services.target or "wiki_zh").strip()
    adapter_code = (settings.services.adapter_id or "openkb-probe").strip()
    mode = (settings.services.adapter_mode or "whitebox").strip()
    if mode not in {"blackbox", "greybox", "whitebox"}:
        mode = "whitebox"
    inserted = {"system": 0, "adapter": 0, "dataset": 0, "metric_definition": 0, "metric_target": 0}

    def ensure_system() -> int:
        row = connection.execute("SELECT id FROM system WHERE system_code = ?", (target,)).fetchone()
        if row is not None:
            return int(row[0])
        cur = connection.execute(
            "INSERT INTO system(system_code, name, description, status, operator, created_at, updated_at) "
            "VALUES (?, ?, ?, 'active', 'operator', ?, ?)",
            (target, target, "正式运行目录目标（非业务数据）", now, now),
        )
        inserted["system"] += 1
        return int(cur.lastrowid)

    system_id = ensure_system()
    row = connection.execute("SELECT id FROM adapter WHERE adapter_code = ?", (adapter_code,)).fetchone()
    if row is None:
        connection.execute(
            "INSERT INTO adapter(adapter_code, system_id, name, mode, version, tag, endpoint, "
            "token_configured, probes_available, probe_features, capability_manifest, "
            "negotiation_status, operator, created_at, updated_at, status) "
            "VALUES (?, ?, ?, ?, '1.0.0', 'runtime-catalog', ?, 0, ?, ?, ?, 'done', 'operator', ?, ?, 'active')",
            (
                adapter_code, system_id, f"{adapter_code} ({target})", mode,
                settings.services.probe.base_url or "http://127.0.0.1:8120",
                json.dumps(["query", "retrieve", "audit"], ensure_ascii=False),
                json.dumps({"probes": ["query", "retrieve", "audit"], "modes": ["greybox"]}, ensure_ascii=False),
                json.dumps({"source": "runtime-catalog", "target": target}, ensure_ascii=False),
                now, now,
            ),
        )
        inserted["adapter"] += 1

    fastgpt = target.lower() == "fastgpt"
    if fastgpt:
        qa_file = root_path / "eval" / "datasets" / "LOCAL-2026-EXPANDED" / "qa.jsonl"
        counts: dict[str, int] = {}
        if qa_file.is_file():
            for line in qa_file.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    code = str(item.get("dataset_id") or "")
                    counts[code] = counts.get(code, 0) + 1
        dataset_files = {
            code: qa_file for code in ("QA-D1", "QA-D2", "QA-D3") if counts.get(code)
        }
        dataset_version = hashlib.sha256(qa_file.read_bytes()).hexdigest()[:16] if qa_file.is_file() else "ed723a175597a21a"
        dataset_track = settings.services.track or "PUBLIC"
        batch_label = "LOCAL-2026-EXPANDED"
    else:
        dataset_files = {
            "QA-D1": root_path / "data" / "wiki_e2e" / "QA-D1.cases.jsonl",
            "QA-D2": root_path / "data" / "wiki_e2e" / "QA-D2.cases.jsonl",
            "QA-D3": root_path / "data" / "wiki_e2e" / "QA-D3.cases.jsonl",
        }
        counts = {}
        dataset_version = "wiki-v1"
        dataset_track = "PRIVATE"
        batch_label = "runtime-catalog"
    for code, path in dataset_files.items():
        if not path.is_file():
            continue
        row = connection.execute(
            "SELECT id FROM dataset WHERE dataset_code = ? ORDER BY id LIMIT 1", (code,),
        ).fetchone()
        if row is not None:
            continue
        count = counts.get(code) if fastgpt else sum(
            1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
        )
        connection.execute(
            "INSERT INTO dataset(dataset_code, version, name, dimension, track, group_name, "
            "total_cases, annotated_cases, pending_cases, deleted_cases, batch_label, "
            "version_locked, is_current, created_at, updated_at) "
            "VALUES (?, ?, ?, 'quality', ?, 'retrieval_qa', ?, ?, 0, 0, ?, 1, 1, ?, ?)",
            (code, dataset_version, f"{target} {code}", dataset_track, count, count, batch_label, now, now),
        )
        inserted["dataset"] += 1

    registry_path = (
        root_path / "config" / "metric_registry.json"
        if fastgpt else root_path / "data" / "wiki_e2e" / "metric_registry.json"
    )
    definitions_path = root_path / "config" / "metric_definitions.json"
    registry: dict[str, dict[str, Any]] = {}
    definitions: list[dict[str, Any]] = []
    if registry_path.is_file():
        try:
            for item in json.loads(registry_path.read_text(encoding="utf-8")).get("metrics", []):
                if isinstance(item, dict) and item.get("metric_id"):
                    registry[str(item["metric_id"])] = item
        except Exception:
            registry = {}
    if definitions_path.is_file():
        try:
            definitions = [
                item for item in json.loads(definitions_path.read_text(encoding="utf-8")).get("metrics", [])
                if isinstance(item, dict) and item.get("metric_code")
            ]
        except Exception:
            definitions = []
    if not definitions and registry:
        definitions = [
            {
                "metric_code": code, "name": code, "layer": "M1", "dimension": "quality",
                "formula": code, "formula_source": "metric_registry", "depends_probes": ["retrieve"],
                "backend_type": item.get("backend_type") or "deterministic",
                "trigger_levels": item.get("trigger_levels") or ["T2"],
            }
            for code, item in registry.items()
        ]
    fallback = {
        "recall_in_domain": {"trigger_levels": ["T1", "T2", "T3"], "backend_type": "deterministic"},
        "recall_cross_domain": {"trigger_levels": ["T1", "T2", "T3"], "backend_type": "deterministic"},
        "recall_multi_hop": {"trigger_levels": ["T0", "T1", "T2", "T3"], "backend_type": "deterministic"},
    }
    for order, definition in enumerate(definitions, start=1):
        code = str(definition["metric_code"])
        reg = registry.get(code) or fallback.get(code) or {}
        trigger_levels = definition.get("trigger_levels") or reg.get("trigger_levels") or ["T2"]
        backend_type = definition.get("backend_type") or reg.get("backend_type") or "deterministic"
        if backend_type not in {"deterministic", "llm_judge"}:
            backend_type = "deterministic"
        layer = str(definition.get("layer") or "M1")
        dimension = str(definition.get("dimension") or "quality")
        if layer not in {"M1", "M2", "M3"}:
            layer = "M1"
        if dimension not in {"quality", "security", "asset", "business"}:
            dimension = "quality"
        cursor = connection.execute(
            "INSERT OR IGNORE INTO metric_definition(metric_code, name, layer, dimension, formula, "
            "formula_source, depends_probes, backend_type, trigger_levels, min_sample_size, "
            "ci_method, display_order, is_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (
                code, str(definition.get("name") or code), layer, dimension,
                str(definition.get("formula") or code), str(definition.get("formula_source") or "metric_registry"),
                json.dumps(definition.get("depends_probes") or ["retrieve"], ensure_ascii=False),
                backend_type, json.dumps(trigger_levels, ensure_ascii=False),
                int(definition.get("min_sample_size") or 20), definition.get("ci_method"), order,
            ),
        )
        if cursor.rowcount > 0:
            inserted["metric_definition"] += 1

    targets_path = root_path / "config" / "metric_targets.json"
    if targets_path.is_file():
        try:
            targets = json.loads(targets_path.read_text(encoding="utf-8")).get("targets", {})
        except Exception:
            targets = {}
        operator_map = {"at_least": "gte", "gte": "gte", "at_most": "lte", "lte": "lte", "eq": "eq"}
        for code, item in targets.items():
            if not isinstance(item, dict):
                continue
            row = connection.execute(
                "SELECT id FROM metric_target WHERE metric_code = ? AND system_id IS NULL", (str(code),),
            ).fetchone()
            if row is not None:
                continue
            relation = operator_map.get(str(item.get("operator") or "gte"), "gte")
            connection.execute(
                "INSERT INTO metric_target(metric_code, system_id, target_value, target_relation, "
                "tolerance_pp, effective_from) VALUES (?, NULL, ?, ?, 0.05, ?)",
                (str(code), float(item.get("value") or 0.0), relation, "2026-01-01T00:00:00+00:00"),
            )
            inserted["metric_target"] += 1
    connection.commit()
    return inserted


__all__ = [
    "DEFAULT_SHARED_RUN", "PROJECT_ROOT", "build_formal_router", "build_live_runner",
    "ensure_runtime_catalog", "inspect_formal_capabilities", "resolve_runtime_binding",
]
