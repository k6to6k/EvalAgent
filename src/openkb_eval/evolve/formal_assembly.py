"""W1 formal-service capability inspection and explicit live runner assembly.

No capability is silently replaced by a mock.  The acceptance host may start
with unavailable capabilities clearly reported; the formal profile refuses to
start until every required live dependency is configured and reachable.
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any

from openkb_eval import version as version_module
from openkb_eval.agent_core.agent_settings import AgentSettings, load_agent_settings
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.entry_config import build_llm_config
from openkb_eval.evolve.live_services import validate_services
from openkb_eval.judge.calibration import calibration_to_dict, load_calibration


def _cap(capability: str, ok: bool, reason: str, **detail: Any) -> dict[str, Any]:
    return {"capability": capability, "available": bool(ok), "reason": reason, **detail}


def _optional(path: str | Path | None, label: str) -> dict[str, Any]:
    if not path:
        return _cap(label, False, "未配置")
    p = Path(path)
    if p.is_file():
        return _cap(label, True, "文件存在", path=str(p), sha256=hashlib.sha256(p.read_bytes()).hexdigest())
    return _cap(label, False, "文件不存在", path=str(p))


def inspect_formal_capabilities(
    *,
    config_path: str | Path | None,
    handoff_db: str | Path,
    accounts: dict[str, dict[str, str]],
    approvers: tuple[Any, ...],
    calibration_path: str | Path | None = None,
    judge_consumer_url: str | None = None,
    target_id: str | None = None,
) -> dict[str, Any]:
    """Inspect configuration and reachable services without returning secrets."""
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
        # The local consumer service may be migrated and importable, but a
        # formal capability still needs an explicitly configured, reachable
        # endpoint.  Never treat module presence as a running service.
        capabilities.append(_cap("judge_consumer", False, "未配置裁判校准消费端地址"))
    else:
        try:
            url = judge_consumer_url.rstrip("/") + "/health"
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=3) as response:
                status_code = getattr(response, "status", None) or response.getcode()
                data = json.loads(response.read().decode("utf-8"))
            # The migrated consumer reloads the calibration on each request and
            # reports judge_version, prompt_version and the raw file digest.
            # Bind availability to both versions from the configured target;
            # a reachable consumer serving another/unknown revision is not ok.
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
        for name in ("live_runner", "probe", "dataset", "metric", "llm", "real_data", "rules"):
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
    rules_path = settings.perception.rules_path
    rules_ok = bool(rules_path) and Path(rules_path).is_file() and "example" not in Path(rules_path).name
    capabilities.append(_cap("rules", rules_ok, "非示例规则文件存在" if rules_ok else "需配置非示例规则文件", path=rules_path))
    history_db = settings.services.history_db
    history_ok = bool(history_db) and Path(history_db).is_file()
    history_run = settings.services.history_run_code
    capabilities.append(_cap("real_data", history_ok and bool(history_run),
                             "真实共享输入库与锚点已配置" if history_ok and history_run else "缺真实输入库/锚点",
                             database_path=history_db, run_code=history_run))
    try:
        validate_services(settings, trigger_level=__import__("openkb_eval.agent_core.models", fromlist=["TriggerLevel"]).TriggerLevel.T2)
        services_reason = "真实 Probe/Dataset/Metric 配置与令牌环境变量齐全"
        services_ok = True
    except ConfigError as exc:
        services_reason = str(exc)[:400]
        services_ok = False
    for name in ("probe", "dataset", "metric", "live_runner"):
        capabilities.append(_cap(name, services_ok, services_reason))
    try:
        llm = build_llm_config(settings)
        llm_ok = bool(llm.base_url) and "example" not in llm.base_url
        capabilities.append(_cap("llm", llm_ok, "诊断模型配置齐全" if llm_ok else "模型地址仍为示例域名",
                                 model=llm.model))
    except ConfigError as exc:
        capabilities.append(_cap("llm", False, str(exc)[:400]))
    return _summary(capabilities)


def _summary(capabilities: list[dict[str, Any]]) -> dict[str, Any]:
    required = ("handoff_db", "server_identity", "agent_config", "rules", "real_data",
                "probe", "dataset", "metric", "llm", "live_runner", "judge_consumer",
                "judge_calibration_target", "judge_calibration_state")
    by_name = {item["capability"]: item for item in capabilities}
    missing = [name for name in required if not by_name.get(name, {}).get("available")]
    return {
        "version": version_module.__version__,
        "ready": not missing,
        "missing": missing,
        "capabilities": capabilities,
    }


__all__ = ["inspect_formal_capabilities"]
